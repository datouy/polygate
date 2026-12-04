"""FastAPI 网关服务。

统一 /v1/chat/completions、/v1/embeddings、/v1/audio/transcriptions，
支持流式透传、多 Key 轮询、权重负载均衡、故障切换、令牌桶限流（内存/Redis）、
熔断器、能力约束路由、SQLite 持久化、请求日志与多模型重放、Provider 兼容性探测、
预算预占租约、按 Key 成本记账、Prometheus 指标与管理面板，并支持在线修改配置后热重载。

错误语义约定（对客户端友好）：
* 上游 4xx（401/403/404/422 等）原样回传状态码与响应体，客户端才能区分
  「参数写错」「Key 失效」这类自身问题，而不是一律当成网关故障（502）。
* 上游 429/5xx/连接错误才触发换 Key / 换 Provider 的故障切换。
* 所有错误响应都带 ``X-Request-ID``，并透传上游 ``Retry-After`` / ``ratelimit-*``。
"""

from __future__ import annotations

import asyncio
import copy
import hmac
import json
import logging
import math
import os
import random
import tempfile
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import quote

import httpx
from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import __version__
from .admin import ADMIN_HTML, WEB_DIR
from .budget import BudgetLedger
from .clients import QuotaChecker
from .compat import CompatibilityStore
from .config import load_config
from .configstore import ConfigStore, merge_config
from .cost import CostTracker, compute_cost, pricing_revision, worst_case_pricing
from .db import BatchWriter, sqlite_storage_snapshot
from .demo import DemoUpstream, demo_config, demo_status, seed_demo_history
from .errors import (
    GatewayError,
    UpstreamError,
    default_error_type,
    is_client_error,
    is_key_error,
    is_rate_limited,
    is_retryable,
)
from .governance import AdminIdentity, GovernanceStore
from .metrics import Metrics
from .migrations import prepare_schema_upgrade
from .ratelimit import RateLimiter
from .requestlog import RequestLog
from .retention import expire_before
from .router import Candidate
from .runtime import RuntimeState, mask_key
from .schemas import (
    AdminLoginRequest,
    AdminUserCreate,
    AdminUserPatch,
    ChatRequest,
    ClientKeyCreate,
    ClientKeyPatch,
    CompatibilityProbeRequest,
    ConfigPatch,
    ConfigRollbackRequest,
    EmbeddingsRequest,
    ImagesGenerationRequest,
    ProviderTestRequest,
    ReplayLabRequest,
    RerankRequest,
    ResponsesRequest,
    SpeechRequest,
)
from .secretstore import ProviderSecretStore
from .stats import Stats
from .store import UsageStore
from .telemetry import access_log, configure_logging, configure_otel
from .virtualkeys import VirtualKeyStore, hash_client_key

# 透传给客户端的上游响应头（排除 x-request-id，它另存为 X-Upstream-Request-Id）
_PASSTHROUGH_HEADERS = (
    "retry-after",
    "ratelimit-limit",
    "ratelimit-remaining",
    "ratelimit-reset",
    "ratelimit-limit-tokens",
    "ratelimit-remaining-tokens",
    "ratelimit-reset-tokens",
)

# 请求体大小上限（字节）。默认 10MB，防止单个超大请求打爆内存/日志库。
MAX_REQUEST_BYTES = int(os.environ.get("POLYGATE_MAX_REQUEST_BYTES", 10 * 1024 * 1024))
MAX_AUDIO_BYTES = int(os.environ.get("POLYGATE_MAX_AUDIO_BYTES", 25 * 1024 * 1024))
MAX_ERROR_BYTES = 64 * 1024
MAX_SSE_EVENT_BYTES = 1024 * 1024
_ADMIN_SESSION_COOKIE = "polygate_session"
_ADMIN_CSRF_COOKIE = "polygate_csrf"
_LOG = logging.getLogger(__name__)


def _header_text(value: Any) -> str:
    """把可能含中文或控制字符的标识安全放入 HTTP 响应头。"""
    return quote(str(value or ""), safe="._-:")


class RequestTooLarge(Exception):
    pass


class UpstreamResponseTooLarge(Exception):
    pass


class _DisconnectAwareStreamingResponse(StreamingResponse):
    """Stream SSE while owning the single ASGI receive/disconnect listener."""

    def __init__(self, *args, disconnect_event: asyncio.Event, outcome_holder: dict, **kwargs):
        super().__init__(*args, **kwargs)
        self.disconnect_event = disconnect_event
        self.outcome_holder = outcome_holder

    @staticmethod
    async def _wait_for_disconnect(receive) -> None:
        while True:
            message = await receive()
            if message.get("type") == "http.disconnect":
                return

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") != "http":
            await super().__call__(scope, receive, send)
            return
        stream_task = asyncio.create_task(self.stream_response(send))
        disconnect_task = asyncio.create_task(self._wait_for_disconnect(receive))
        try:
            done, _ = await asyncio.wait(
                {stream_task, disconnect_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if stream_task in done:
                try:
                    await stream_task
                except OSError:
                    self.disconnect_event.set()
                    callback = self.outcome_holder.get("disconnect_finalizer")
                    if callable(callback):
                        await callback()
                    if hasattr(self.body_iterator, "aclose"):
                        await self.body_iterator.aclose()
                    raise
            else:
                self.disconnect_event.set()
                callback = self.outcome_holder.get("disconnect_finalizer")
                if callable(callback):
                    await callback()
                stream_task.cancel()
                try:
                    await stream_task
                except asyncio.CancelledError:
                    pass
        finally:
            for task in (stream_task, disconnect_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(stream_task, disconnect_task, return_exceptions=True)
        if self.background is not None and not self.disconnect_event.is_set():
            await self.background()


async def _bounded_error_bytes(resp: httpx.Response) -> bytes:
    out = bytearray()
    async for chunk in resp.aiter_bytes():
        out.extend(chunk[: MAX_ERROR_BYTES - len(out)])
        if len(out) >= MAX_ERROR_BYTES:
            break
    return bytes(out)


async def _read_limited_response(resp: httpx.Response, limit: int) -> bytes:
    """Read through the transport without buffering beyond a configured cap."""
    out = bytearray()
    async for chunk in resp.aiter_bytes():
        if limit > 0 and len(out) + len(chunk) > limit:
            raise UpstreamResponseTooLarge
        out.extend(chunk)
    return bytes(out)


def _retry_after_seconds(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return min(5.0, max(0.0, float(value)))
    except (TypeError, ValueError):
        return None


def _resolve_config_path(config):
    """解析配置来源：显式参数 > 环境变量 > config.yaml > config.example.yaml。"""
    if config:
        return config
    env = os.environ.get("POLYGATE_CONFIG")
    if env:
        return env
    if os.path.exists("config.yaml"):
        return "config.yaml"
    return "config.example.yaml"


def _validate_secure_mode(cfg: dict, *, demo: bool) -> None:
    """Fail closed when production explicitly requests secure deployment."""
    required = os.environ.get("POLYGATE_REQUIRE_SECURE", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    if not required or demo:
        return
    auth = cfg.get("auth") if isinstance(cfg.get("auth"), dict) else {}
    gateway_key = str(auth.get("api_key") or "").strip()
    admin_key = str(auth.get("admin_key") or "").strip()
    errors: list[str] = []
    if not gateway_key or gateway_key == "change-me":
        errors.append("auth.api_key must be set to a non-default value")
    master_key = os.environ.get("POLYGATE_MASTER_KEY", "").strip()
    if not master_key:
        errors.append("POLYGATE_MASTER_KEY is required for encrypted provider credentials")
    elif len(master_key) < 32:
        errors.append("POLYGATE_MASTER_KEY must contain at least 32 characters")
    admin_username = os.environ.get("POLYGATE_ADMIN_USERNAME", "admin").strip()
    admin_password = os.environ.get("POLYGATE_ADMIN_PASSWORD", "")
    has_admin_account = bool(admin_password.strip() and admin_username)
    has_separate_admin_key = bool(admin_key and admin_key != gateway_key and admin_key != "change-me")
    if not has_admin_account and not has_separate_admin_key:
        errors.append("configure POLYGATE_ADMIN_PASSWORD or a separate auth.admin_key")
    elif admin_password and len(admin_password) < 10:
        errors.append("POLYGATE_ADMIN_PASSWORD must contain at least 10 characters")
    if admin_password and len(admin_username) > 80:
        errors.append("POLYGATE_ADMIN_USERNAME must be at most 80 characters")
    if errors:
        raise RuntimeError("secure mode configuration rejected: " + "; ".join(errors))


def _merge_config_patch(overrides: dict, payload: ConfigPatch) -> tuple[dict, list[str]]:
    result = copy.deepcopy(overrides)
    changed: list[str] = []
    provider_updates = payload.providers
    if provider_updates:
        target = result.setdefault("providers", {})
        for name, patch in provider_updates.items():
            values = patch.model_dump(exclude_unset=True, exclude_none=True)
            if values:
                target.setdefault(name, {}).update(values)
                changed.append(name)
    if payload.budget is not None:
        values = payload.budget.model_dump(exclude_unset=True, exclude_none=True)
        if values:
            result.setdefault("budget", {}).update(values)
            changed.append("budget")
    if payload.routing is not None:
        values = payload.routing.model_dump(exclude_unset=True, exclude_none=True)
        if values:
            result.setdefault("routing", {}).update(values)
            changed.append("routing")
    if payload.privacy is not None:
        values = payload.privacy.model_dump(exclude_unset=True, exclude_none=True)
        if values:
            result.setdefault("privacy", {}).update(values)
            changed.append("privacy")
    if payload.models:
        models = result.setdefault("models", [])
        by_name = {item.get("name"): item for item in models if isinstance(item, dict) and item.get("name")}
        for model in payload.models:
            values = model.model_dump(exclude_unset=True, exclude_none=True)
            existing = by_name.get(model.name)
            if existing is None:
                existing = {"name": model.name}
                models.append(existing)
                by_name[model.name] = existing
            incoming_routes = values.get("providers")
            old_routes = existing.get("providers")
            if isinstance(incoming_routes, list) and isinstance(old_routes, list):
                priced_routes = {
                    (route.get("provider"), route.get("model")): route.get("pricing")
                    for route in old_routes
                    if isinstance(route, dict) and route.get("pricing") is not None
                }
                for route in incoming_routes:
                    if not isinstance(route, dict) or "pricing" in route:
                        continue
                    pricing = priced_routes.get((route.get("provider"), route.get("model")))
                    if pricing is not None:
                        route["pricing"] = copy.deepcopy(pricing)
            existing.update(values)
            changed.append(f"model:{model.name}")
    return result, changed


def _config_diff(before: dict, after: dict) -> list[dict]:
    changes: list[dict] = []
    old_providers = before.get("providers") or {}
    new_providers = after.get("providers") or {}
    for name in sorted(set(old_providers) | set(new_providers)):
        old = old_providers.get(name)
        new = new_providers.get(name)
        if old is None:
            changes.append({"kind": "provider", "title": name, "detail": "添加"})
        elif new is None:
            changes.append({"kind": "provider", "title": name, "detail": "移除"})
        else:
            fields = []
            if old.get("base_url") != new.get("base_url"):
                fields.append("Base URL")
            if old.get("timeout") != new.get("timeout"):
                fields.append("超时")
            if (old.get("key_hint"), old.get("key_count")) != (new.get("key_hint"), new.get("key_count")):
                fields.append("密钥")
            if fields:
                changes.append({"kind": "provider", "title": name, "detail": "、".join(fields)})

    old_models = {item.get("name"): item for item in (before.get("models") or []) if item.get("name")}
    new_models = {item.get("name"): item for item in (after.get("models") or []) if item.get("name")}
    for name in sorted(set(old_models) | set(new_models)):
        old = old_models.get(name)
        new = new_models.get(name)
        if old is None:
            changes.append({"kind": "model", "title": name, "detail": "添加"})
        elif new is None:
            changes.append({"kind": "model", "title": name, "detail": "移除"})
        elif old.get("routes") != new.get("routes") or old.get("kind") != new.get("kind"):
            changes.append({"kind": "model", "title": name, "detail": "路由"})
    if before.get("budget") != after.get("budget"):
        changes.append({"kind": "budget", "title": "预算", "detail": "更新"})
    if before.get("routing") != after.get("routing"):
        changes.append({"kind": "routing", "title": "能力路由", "detail": "更新"})
    if before.get("privacy") != after.get("privacy"):
        changes.append({"kind": "privacy", "title": "隐私策略", "detail": "更新"})
    return changes


_HISTORY_SECRET_KEYS = frozenset(
    {
        "admin_key",
        "api_key",
        "api_keys",
        "client_keys",
        "password",
        "private_key",
        "secret",
        "token",
    }
)


def _history_safe_config(value: Any) -> Any:
    """Remove credential material before a configuration snapshot enters history."""
    if isinstance(value, dict):
        return {
            str(key): _history_safe_config(item)
            for key, item in value.items()
            if str(key).lower() not in _HISTORY_SECRET_KEYS
        }
    if isinstance(value, list):
        return [_history_safe_config(item) for item in value]
    return copy.deepcopy(value)


def _upstream_headers(resp: httpx.Response) -> dict:
    """透传上游的排障/限流响应头，并把上游 x-request-id 改名避免与网关冲突。"""
    out: dict = {}
    if resp.headers.get("x-request-id"):
        out["X-Upstream-Request-Id"] = resp.headers["x-request-id"]
    for name in _PASSTHROUGH_HEADERS:
        if name in resp.headers:
            out[name] = resp.headers[name]
    return out


def _response_payload(response: Response, include_response: bool) -> tuple[Any, int, int]:
    """把内部上游响应转换成管理员摘要，并始终尽力提取 usage。"""
    raw = bytes(getattr(response, "body", b"") or b"")
    if not raw:
        return None, 0, 0
    try:
        data = json.loads(raw)
    except Exception:
        preview = raw[: 64 * 1024].decode("utf-8", "replace")
        return (preview if include_response else None), 0, 0
    prompt, completion = _usage_from_payload(data)
    if not include_response:
        return None, prompt, completion
    encoded = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    if len(encoded) > 256 * 1024:
        return {"truncated": True, "preview": encoded[: 256 * 1024]}, prompt, completion
    return data, prompt, completion


def _usage_from_payload(data: Any) -> tuple[int, int]:
    if not isinstance(data, dict):
        return 0, 0
    usage = data.get("usage")
    if not isinstance(usage, dict):
        response = data.get("response")
        usage = response.get("usage") if isinstance(response, dict) else None
    if not isinstance(usage, dict):
        usage = {}
    try:
        prompt = int(usage.get("prompt_tokens", usage.get("input_tokens", 0)) or 0)
        completion = int(usage.get("completion_tokens", usage.get("output_tokens", 0)) or 0)
        total = int(usage.get("total_tokens", 0) or 0)
    except (TypeError, ValueError):
        return 0, 0
    if prompt <= 0 and total > 0:
        prompt = max(0, total - completion)
    return prompt, completion


def _cached_tokens_from_payload(data: Any) -> int:
    if not isinstance(data, dict):
        return 0
    candidates: list[dict] = []
    usage = data.get("usage")
    if isinstance(usage, dict):
        candidates.append(usage)
    response = data.get("response")
    response_usage = response.get("usage") if isinstance(response, dict) else None
    if isinstance(response_usage, dict):
        candidates.append(response_usage)
    # Some compatible providers place the details object at the response root.
    candidates.append(data)
    for container in candidates:
        details = (
            container.get("prompt_tokens_details")
            or container.get("input_tokens_details")
            or {}
        )
        if not isinstance(details, dict):
            continue
        value = details.get("cached_tokens")
        if value is None:
            value = container.get("cached_tokens", 0)
        try:
            cached = max(0, int(value or 0))
        except (TypeError, ValueError):
            continue
        if cached:
            return cached
    return 0


def _billing_units(endpoint: str, request: Any, response: Any = None) -> dict:
    """Derive billable non-token units from a request and its response."""
    units: dict[str, float] = {"requests": 1.0}
    body = request if isinstance(request, dict) else {}
    data = response if isinstance(response, dict) else {}
    if endpoint == "/v1/images/generations":
        try:
            count = int(body.get("n") or 1)
        except (TypeError, ValueError):
            count = 1
        rendered = data.get("data")
        if isinstance(rendered, list):
            count = len(rendered)
        units["images"] = max(0, count)
    if endpoint == "/v1/audio/speech":
        value = body.get("input")
        if isinstance(value, str):
            units["characters"] = len(value)
    if endpoint in {"/v1/audio/transcriptions", "/v1/audio/translations"}:
        value = data.get("text")
        if isinstance(value, str):
            units["characters"] = len(value)
    if endpoint == "/v1/rerank":
        documents = body.get("documents")
        if isinstance(documents, list):
            units["documents"] = len(documents)
    usage = data.get("usage") if isinstance(data, dict) else None
    duration = data.get("duration_seconds", data.get("duration"))
    if duration is None and isinstance(usage, dict):
        duration = usage.get("duration_seconds", usage.get("duration"))
    try:
        seconds = max(0.0, float(duration or 0))
    except (TypeError, ValueError):
        seconds = 0.0
    if seconds:
        units["seconds"] = seconds
    return units


def _normalize_requirements(values) -> set[str]:
    if isinstance(values, str):
        values = values.split(",")
    if not isinstance(values, (list, tuple, set)):
        return set()
    return {str(value).strip().lower() for value in values if str(value).strip()}


def _contains_image_input(value: Any) -> bool:
    if isinstance(value, dict):
        if str(value.get("type") or "").lower() in ("image_url", "input_image"):
            return True
        return any(_contains_image_input(item) for item in value.values())
    if isinstance(value, list):
        return any(_contains_image_input(item) for item in value)
    return False


def _detected_requirements(payload: dict, explicit: set[str] | None = None) -> set[str]:
    required = set(explicit or set())
    if payload.get("stream"):
        required.add("stream")
    if payload.get("tools") or payload.get("tool_choice"):
        required.add("tools")
    response_format = payload.get("response_format")
    if isinstance(response_format, dict) and response_format.get("type") in (
        "json_object",
        "json_schema",
    ):
        required.add("json")
    if _contains_image_input(payload.get("messages")) or _contains_image_input(payload.get("input")):
        required.add("vision")
    modalities = payload.get("modalities")
    if isinstance(modalities, list):
        normalized = {str(item).lower() for item in modalities}
        if "image" in normalized:
            required.add("vision")
        if "audio" in normalized:
            required.add("audio")
    return required


def _error_body(message: str, error_type: str, code: str | None = None) -> dict:
    """构造 OpenAI 兼容的错误体。

    用 ``{"error": {...}}`` 而不是 FastAPI 默认的 ``{"detail": ...}``，
    这样 OpenAI 官方 SDK 才能正确识别错误类型并决定是否重试。
    """
    err: dict = {"message": message, "type": error_type}
    if code:
        err["code"] = code
    return {"error": err}


def _gateway_error_response(exc: GatewayError, req_id: str | None = None) -> Response:
    """把 GatewayError 渲染成客户端响应。

    * 状态码沿用上游语义（400/401/404/429 …），而不是一律 502。
    * 若上游给了原始 body 且是 JSON，则原样回传，保留上游的细节。
    * 错误响应同样带 ``X-Request-ID``，客户端可与请求日志对齐。
    * 透传 ``Retry-After`` / ``ratelimit-*``，让客户端知道何时该退避重试。
    """
    headers = dict(exc.headers or {})
    if req_id:
        headers["X-Request-ID"] = req_id

    body = exc.body
    if body:
        try:
            parsed = json.loads(body)
        except Exception:
            parsed = None
        if isinstance(parsed, dict) and "error" in parsed:
            payload = parsed
        elif isinstance(parsed, dict):
            payload = _error_body(exc.message, exc.error_type, exc.code)
        else:
            payload = _error_body(exc.message, exc.error_type, exc.code)
    else:
        payload = _error_body(exc.message, exc.error_type, exc.code)

    return Response(
        content=json.dumps(payload, ensure_ascii=False),
        status_code=exc.status_code,
        media_type="application/json",
        headers=headers,
    )


def _timeout_for(prov) -> httpx.Timeout:
    """让每个 Provider 的 timeout 配置真正生效。"""
    t = float(getattr(prov, "timeout", None) or 120.0)
    return httpx.Timeout(t, connect=min(10.0, t))


def _delivery_state_for_error(exc: httpx.HTTPError) -> str:
    """Classify whether a failed request may have reached the provider."""
    if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
        return "not_sent"
    return "outcome_unknown"


def _extract_stream_usage(line: bytes, usage: dict) -> dict:
    """从一条 SSE ``data:`` 行里提取 usage（OpenAI 兼容：usage 在末尾一次性给出）。"""
    line = line.strip()
    if not line.startswith(b"data:"):
        return usage
    data = line[5:].strip()
    if not data or data == b"[DONE]":
        return usage
    # 绝大多数 delta 行不含 usage：先做子串判断，避免对每个 token 块都做 json.loads
    if b'"usage"' not in data:
        return usage
    try:
        obj = json.loads(data)
    except Exception:
        return usage
    u = obj.get("usage") if isinstance(obj, dict) else None
    if isinstance(u, dict) is False and isinstance(obj, dict):
        response = obj.get("response")
        u = response.get("usage") if isinstance(response, dict) else None
    if isinstance(u, dict):
        try:
            prompt = int(u.get("prompt_tokens", u.get("input_tokens", 0)) or 0)
            completion = int(u.get("completion_tokens", u.get("output_tokens", 0)) or 0)
            total = int(u.get("total_tokens", 0) or 0)
        except (TypeError, ValueError):
            return usage
        if prompt:
            usage["prompt_tokens"] = prompt
        if completion:
            usage["completion_tokens"] = completion
        if total or prompt or completion:
            usage["total_tokens"] = total or prompt + completion
        cached = _cached_tokens_from_payload(obj)
        if cached:
            usage["cached_tokens"] = cached
    return usage


def _pop_sse_event(buffer: bytearray) -> bytes | None:
    """Return one complete SSE event while preserving its original bytes."""
    candidates = [(idx, len(marker)) for marker in (b"\n\n", b"\r\n\r\n") if (idx := buffer.find(marker)) >= 0]
    if not candidates:
        return None
    index, marker_len = min(candidates, key=lambda item: item[0])
    end = index + marker_len
    event = bytes(buffer[:end])
    del buffer[:end]
    return event


def _sse_event_payload(event: bytes) -> tuple[str, bytes]:
    normalized = event.replace(b"\r\n", b"\n")
    event_name = ""
    data_lines: list[bytes] = []
    for line in normalized.split(b"\n"):
        if line.startswith(b"event:"):
            event_name = line[6:].strip().decode("utf-8", "replace")
        elif line.startswith(b"data:"):
            data_lines.append(line[5:].lstrip())
    return event_name, b"\n".join(data_lines).strip()


def _stream_terminal_state(event: bytes, endpoint: str) -> str | None:
    """Detect an explicit SSE terminal for Chat or Responses protocols."""
    event_name, data = _sse_event_payload(event)
    if data == b"[DONE]":
        return "done"
    obj: dict | None = None
    if data:
        try:
            parsed = json.loads(data)
            obj = parsed if isinstance(parsed, dict) else None
        except Exception:
            obj = None
    kind = str((obj or {}).get("type") or event_name or "")
    if endpoint.endswith("/responses"):
        if kind == "response.completed":
            return "done"
        if kind == "response.failed":
            return "upstream_error"
        if kind == "response.incomplete":
            return "incomplete"
    if kind in {"response.completed"}:
        return "done"
    if kind in {"response.failed"}:
        return "upstream_error"
    return None


def _stream_gateway_error_event(message: str, *, code: str, error_type: str = "upstream_stream_error") -> bytes:
    payload = json.dumps(
        {"error": {"message": message, "type": error_type, "code": code}},
        ensure_ascii=False,
    )
    return f"data: {payload}\n\n".encode()


def create_app(config: str | dict | None = None, *, demo: bool | None = None) -> FastAPI:
    configure_logging()
    # 每个 app 实例持有独立状态，避免多实例互相污染。
    client: httpx.AsyncClient | None = None
    stats = Stats()
    metrics = Metrics()
    store: UsageStore | None = None
    reqlog: RequestLog | None = None
    cost: CostTracker | None = None
    compat_store: CompatibilityStore | None = None
    budget_ledger: BudgetLedger | None = None
    writer: BatchWriter | None = None
    quota: QuotaChecker | None = None
    retention_status: dict[str, Any] = {
        "enabled": False,
        "last_run_at": None,
        "last_cutoff": None,
        "calls_deleted": 0,
        "request_bodies_expired": 0,
        "batches": 0,
        "last_error": "",
    }
    retention_future: asyncio.Future | None = None

    demo_enabled = (
        bool(demo)
        if demo is not None
        else os.environ.get("POLYGATE_DEMO", "").strip().lower() in {"1", "true", "yes", "on"}
    )
    demo_upstream: DemoUpstream | None = DemoUpstream() if demo_enabled else None
    demo_temp_dir = tempfile.TemporaryDirectory(prefix="polygate-demo-") if demo_enabled else None
    if demo_upstream is not None:
        # Demo mode is intentionally zero-config and always isolated from real
        # provider credentials and production request data.
        base_cfg = demo_config(demo_upstream.base_url)
        if demo_temp_dir is not None:
            base_cfg["db_path"] = os.path.join(demo_temp_dir.name, "polygate-demo.db")
        config_path = None
    elif isinstance(config, dict):
        base_cfg = copy.deepcopy(config)
        config_path: str | None = None
    else:
        config_path = _resolve_config_path(config)
        base_cfg = load_config(config_path)

    redis_url = os.environ.get("POLYGATE_REDIS_URL", "").strip()
    if redis_url and not demo_enabled:
        redis_cfg = base_cfg.setdefault("redis", {})
        if not isinstance(redis_cfg, dict):
            raise RuntimeError("redis configuration must be an object")
        redis_cfg["url"] = redis_url

    _validate_secure_mode(base_cfg, demo=demo_enabled)

    # 数据库路径优先级：环境变量 POLYGATE_DB_PATH > 配置文件 db_path > 默认值。
    # 环境变量用于容器场景：把 DB 显式指到挂载卷内，避免容器重建后数据丢失。
    db_path = os.environ.get("POLYGATE_DB_PATH") or base_cfg.get("db_path", "polygate.db") or None
    schema_upgrade = prepare_schema_upgrade(db_path) if db_path else None
    if schema_upgrade is not None:
        _LOG.warning(
            "verified pre-upgrade backup created at %s; pending schemas=%s",
            schema_upgrade["backup_dir"],
            schema_upgrade["pending"],
        )
    config_history_limit = int(os.environ.get("POLYGATE_CONFIG_HISTORY_LIMIT", "200"))
    config_store = ConfigStore(db_path, history_limit=config_history_limit)
    client_key_store = VirtualKeyStore(db_path)
    secret_store = ProviderSecretStore(db_path)
    governance_store = GovernanceStore(
        db_path,
        session_hours=float(os.environ.get("POLYGATE_SESSION_HOURS", "12")),
    )
    bootstrap_username = os.environ.get("POLYGATE_ADMIN_USERNAME", "admin").strip() or "admin"
    bootstrap_password = os.environ.get("POLYGATE_ADMIN_PASSWORD", "")
    if bootstrap_password and governance_store.user_count() == 0:
        try:
            governance_store.create_user(
                bootstrap_username,
                bootstrap_password,
                role="owner",
                display_name="初始管理员",
            )
        except ValueError as exc:
            if os.environ.get("POLYGATE_REQUIRE_SECURE", "").strip().lower() in {
                "1", "true", "yes", "on",
            } and not demo_enabled:
                raise RuntimeError(f"secure mode administrator bootstrap failed: {exc}") from exc
            _LOG.warning("admin bootstrap skipped: %s", exc)
    initial_overrides = config_store.load()

    def _import_legacy_client_keys(overrides: dict, cfg: dict | None = None) -> bool:
        """Move plaintext configuration keys into the hashed lifecycle store."""
        changed = False
        source = cfg if cfg is not None else base_cfg
        base_auth = source.get("auth") if isinstance(source.get("auth"), dict) else {}
        client_key_store.import_legacy(base_auth.get("client_keys") or [])
        ov_auth = overrides.get("auth")
        if isinstance(ov_auth, dict) and ov_auth.get("client_keys"):
            client_key_store.import_legacy(ov_auth.get("client_keys"))
            ov_auth.pop("client_keys", None)
            if not ov_auth:
                overrides.pop("auth", None)
            changed = True
        return changed

    original_overrides = copy.deepcopy(initial_overrides)
    _import_legacy_client_keys(initial_overrides)
    initial_overrides, _ = secret_store.stage_overrides(initial_overrides)
    if initial_overrides != original_overrides:
        config_store.save(initial_overrides)
    initial_secret_refs = secret_store.referenced(initial_overrides)
    for retained_version in config_store.version_data():
        initial_secret_refs.update(secret_store.referenced(retained_version.get("data") or {}))
    secret_store.prune(initial_secret_refs)
    config_store.record_version(
        config_store.revision(),
        "system",
        "startup",
        _history_safe_config(initial_overrides),
        "启动时当前覆盖配置",
    )

    def _runtime_config(overrides: dict, cfg: dict | None = None) -> dict:
        merged = merge_config(base_cfg if cfg is None else cfg, overrides)
        return secret_store.resolve_merged_config(merged, overrides)

    def _record_config_version(action: str, actor: str, note: str = "") -> int:
        overrides = config_store.load()
        return config_store.record_version(
            config_store.revision(),
            actor,
            action,
            _history_safe_config(overrides),
            note,
        )

    def _prune_provider_secrets() -> int:
        keep = secret_store.referenced(config_store.load())
        for version in config_store.version_data():
            keep.update(secret_store.referenced(version.get("data") or {}))
        return secret_store.prune(keep)

    state = RuntimeState(
        _runtime_config(initial_overrides),
        client_key_store.runtime_records(),
    )

    def _reload_runtime(cfg: dict) -> None:
        state.reload(cfg, client_key_store.runtime_records())

    def _validate_effective_config(overrides: dict) -> tuple[dict, dict]:
        cfg = _runtime_config(overrides)
        providers = cfg.get("providers") if isinstance(cfg.get("providers"), dict) else {}
        for name, provider in providers.items():
            if not isinstance(provider, dict) or not str(provider.get("base_url") or "").strip():
                raise ValueError(f"provider base_url is required: {name}")
        for model in cfg.get("models") or []:
            if not isinstance(model, dict):
                continue
            for route in model.get("providers") or []:
                if not isinstance(route, dict) or route.get("provider") not in providers:
                    provider = route.get("provider") if isinstance(route, dict) else None
                    raise ValueError(f"unknown provider in model route: {provider}")
        probe = None
        try:
            probe = RuntimeState(cfg, client_key_store.runtime_records())
            return cfg, probe.editable()
        finally:
            limiter = probe.limiter if probe is not None else None
            if limiter is not state.limiter and hasattr(limiter, "close"):
                limiter.close()

    def _settle_budget_ticket(
        budget_ticket,
        actual_cost: float,
        *,
        source: str = "actual",
        req_id: str = "",
    ) -> None:
        if quota is None or not budget_ticket:
            return
        try:
            quota.settle_budget(
                budget_ticket,
                actual_cost,
                source=source,
                req_id=req_id,
            )
        except Exception:
            # 结算失败不能把已经成功的上游响应改写成客户端错误。
            metrics.inc("polygate_budget_settle_errors_total", {})

    async def _release_budget_ticket(budget_ticket) -> None:
        if quota is None or not budget_ticket:
            return
        try:
            await asyncio.to_thread(quota.release_budget, budget_ticket)
        except Exception:
            metrics.inc("polygate_budget_release_errors_total", {})

    async def _settle_budget_usage(
        budget_ticket,
        prompt: int,
        completion: int,
        actual_cost: float,
        *,
        req_id: str = "",
    ) -> tuple[float, str]:
        """Settle with reported usage or conservatively fall back to the reserve."""
        if not budget_ticket:
            return actual_cost, "actual" if prompt > 0 or completion > 0 else "unreported_usage"
        if prompt <= 0 and completion <= 0:
            actual_cost = max(actual_cost, float(budget_ticket.get("reserved", 0.0) or 0.0))
            source = "estimated"
        else:
            source = "actual"
        await asyncio.to_thread(
            _settle_budget_ticket,
            budget_ticket,
            actual_cost,
            source=source,
            req_id=req_id,
        )
        return actual_cost, source

    def _new_request_ctx(
        endpoint: str,
        client_name: str,
        budget_ticket,
        snapshot,
        policy=None,
    ) -> dict:
        logical_id = str((budget_ticket or {}).get("logical_id") or uuid.uuid4().hex)
        accounting_key = policy.quota_key if policy is not None else client_name
        if budget_ticket is not None:
            budget_ticket["logical_id"] = logical_id
        return {
            "endpoint": endpoint,
            "client": client_name,
            "accounting_key": accounting_key,
            "logical_id": logical_id,
            "budget_ticket": budget_ticket,
            "delivery_state": "not_sent",
            "deadline_monotonic": time.monotonic() + float(snapshot.total_timeout),
            "total_timeout": float(snapshot.total_timeout),
            "pricing": snapshot.pricing,
            "max_response_bytes": int(getattr(policy, "max_response_bytes", 0) or 0),
            "retain_bodies": bool(snapshot.retain_bodies),
        }

    async def _bind_budget_attempt(budget_ticket, ctx: dict, provider: str) -> None:
        if quota is None or not budget_ticket:
            return
        try:
            await asyncio.to_thread(
                quota.bind_budget_attempt,
                budget_ticket,
                req_id=str(ctx.get("req_id") or ""),
                provider=provider,
            )
        except Exception:
            metrics.inc("polygate_budget_bind_errors_total", {})

    # ---------- 记录与日志 ----------
    async def _record_stats(
        model,
        provider,
        status,
        prompt=0,
        completion=0,
        latency_ms=0.0,
        key_label=None,
        client=None,
        budget_ticket=None,
        ctx=None,
        billable=False,
        cached_prompt_tokens=0,
    ):
        accounting_client = str((ctx or {}).get("accounting_key") or client or "")
        stats.record(
            model,
            provider,
            status,
            prompt,
            completion,
            latency_ms,
            client=accounting_client,
        )
        persisted = True
        if store is not None:
            persisted = await asyncio.to_thread(
                store.record, model, provider, status, prompt, completion, latency_ms
            ) and persisted
        request_cost = 0.0
        usage_reported = prompt > 0 or completion > 0
        outcome_unknown = str((ctx or {}).get("delivery_state") or "") == "outcome_unknown"
        # A 2xx response whose body cannot be recovered is not proof that the
        # provider performed no work.  Record and settle at the reservation or
        # known unit price instead of releasing the budget guard-rail.
        should_record = status == "ok" or usage_reported or bool(billable) or outcome_unknown
        if cost is not None and key_label and should_record:
            request_pricing = (ctx or {}).get("pricing") or state.pricing
            route_pricing = (ctx or {}).get("route_pricing")
            billing_units = (ctx or {}).get("billing_units") or {}
            request_cost = compute_cost(
                prompt,
                completion,
                request_pricing,
                model,
                route_pricing=route_pricing,
                units=billing_units,
                cached_prompt_tokens=cached_prompt_tokens,
            )
            if usage_reported:
                cost_source = "actual"
            elif budget_ticket:
                request_cost = max(
                    request_cost,
                    float((budget_ticket or {}).get("reserved", 0.0) or 0.0),
                )
                cost_source = "estimated"
            else:
                cost_source = "unreported_usage"
            req_id = str((ctx or {}).get("req_id") or "")
            logical_id = str(
                (ctx or {}).get("logical_id")
                or (budget_ticket or {}).get("logical_id")
                or ""
            )
            lease_id = str((budget_ticket or {}).get("id") or "")
            persisted = await asyncio.to_thread(
                cost.add,
                key_label,
                model,
                prompt,
                completion,
                request_cost,
                client=client or "",
                req_id=req_id,
                logical_id=logical_id,
                lease_id=lease_id,
                cost_source=cost_source,
                pricing_revision=pricing_revision(request_pricing, model, route_pricing),
                cached_prompt_tokens=cached_prompt_tokens,
                billing_units=billing_units,
                quota_key=accounting_client,
            ) and persisted
            if request_cost > 0 and quota is not None and accounting_client:
                quota.settle_cost(accounting_client, request_cost)
        if should_record:
            request_cost, _ = await _settle_budget_usage(
                budget_ticket,
                prompt,
                completion,
                request_cost,
                req_id=str((ctx or {}).get("req_id") or ""),
            )
        metrics.inc("polygate_requests_total", {"model": model, "provider": provider, "status": status})
        if status == "error":
            metrics.inc("polygate_errors_total", {"model": model})
        if prompt:
            metrics.inc("polygate_tokens_total", {"model": model, "type": "prompt"}, prompt)
        if completion:
            metrics.inc("polygate_tokens_total", {"model": model, "type": "completion"}, completion)
        if latency_ms:
            metrics.observe("polygate_request_duration_seconds", latency_ms / 1000.0, {"model": model})
        if ctx is not None:
            ctx["persistence_ok"] = bool(persisted)
        if not persisted:
            metrics.inc("polygate_persistence_failures_total", {"model": model, "provider": provider})
        return request_cost, persisted

    async def _log_request(
        ctx,
        provider,
        model_name,
        key_label,
        status,
        status_code,
        latency,
        request,
        response,
        error,
        upstream_model=None,
    ):
        if reqlog is None:
            return True
        if not ctx.get("retain_bodies", True):
            request = None
            response = None
            # Upstream errors can echo prompt or document content.  When body
            # retention is disabled, persist only status and correlation data.
            error = None
        try:
            persisted = await asyncio.to_thread(
                reqlog.log,
                req_id=ctx["req_id"],
                endpoint=ctx["endpoint"],
                model=model_name,
                provider=provider,
                key_label=key_label,
                status=status,
                status_code=status_code,
                latency_ms=latency,
                request=request,
                response=response,
                error=error,
                upstream_model=upstream_model,
                client=ctx.get("client", ""),
                quota_key=ctx.get("accounting_key", ""),
                logical_id=ctx.get("logical_id", ""),
                delivery_state=ctx.get("delivery_state", ""),
            )
            if not persisted:
                metrics.inc("polygate_persistence_failures_total", {"model": model_name, "provider": provider})
            return bool(persisted)
        except Exception:
            metrics.inc("polygate_persistence_failures_total", {"model": model_name, "provider": provider})
            return False

    # ---------- 健康检查 ----------
    async def _ping_provider(prov) -> bool:
        """尝试所有 Key；2xx/3xx 视为健康。

        探测路径固定为 ``GET /models``：这是 OpenAI 兼容协议里最轻量的存在性检查。
        部分厂商不实现该接口（返回 404），此时只要拿到任何 HTTP 响应就说明
        「网络可达、域名有效」——真正的可用性交给业务流量与熔断器判断，
        不应因为 404 就把一个完全可用的 Provider 判死。
        """
        for key in prov.api_keys:
            try:
                resp = await client.get(prov.models_url, headers=prov.headers(key), timeout=5.0)
            except httpx.HTTPError:
                continue
            if resp.status_code < 400:
                return True
            # 404/405 说明该端点不存在，但网络与服务本身是通的 → 视为可达
            if resp.status_code in (404, 405):
                return True
        return False

    async def _health_loop():
        while True:
            await asyncio.sleep(max(5.0, state.health_interval))
            if not state.health_enabled:
                continue
            items = list(state.providers.items())
            if not items:
                continue
            # 并发探测：单个 Provider 卡住不会拖慢其它 Provider 的探测
            results = await asyncio.gather(*(_ping_provider(p) for _, p in items), return_exceptions=True)
            for (name, _), ok in zip(items, results, strict=False):
                circuit = state.circuits.get(name)
                # Reachability (including a 404/405 /models endpoint) is not
                # proof that the business model has recovered.  Only a real
                # half-open business request may close the provider circuit.
                if circuit is not None and ok is not True:
                    circuit.record_probe(False)

    # ---------- Provider 兼容性探测 ----------
    _COMPAT_PROBES = {"models", "chat", "stream_usage", "tools", "json"}
    _COMPAT_CAPABILITY_NAMES = {
        "chat": "chat",
        "stream_usage": "stream",
        "tools": "tools",
        "json": "json",
    }

    def _message_text(data: dict) -> str:
        try:
            content = data["choices"][0]["message"].get("content")
        except (KeyError, IndexError, TypeError):
            return ""
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "".join(str(part.get("text", "")) for part in content if isinstance(part, dict))
        return ""

    async def _compat_call(cand: Candidate, probe: str) -> dict:
        started = time.perf_counter()
        headers = cand.provider.headers(cand.api_key)
        timeout = min(60.0, max(1.0, cand.provider.timeout))
        detail: dict = {}
        status_code: int | None = None
        ok = False
        try:
            if probe == "models":
                resp = await client.get(cand.provider.models_url, headers=headers, timeout=timeout)
                status_code = resp.status_code
                ok = 200 <= resp.status_code < 400
                detail = {
                    "endpoint_present": ok,
                    "reachable": resp.status_code < 500,
                    "rate_limit_headers": _upstream_headers(resp),
                }
                if not ok:
                    detail["error"] = await resp.aread()
                    detail["error"] = bytes(detail["error"])[:500].decode("utf-8", "replace")
                return {
                    "probe": probe,
                    "ok": ok,
                    "status_code": status_code,
                    "latency_ms": round((time.perf_counter() - started) * 1000, 3),
                    "detail": detail,
                }

            payload: dict = {
                "model": cand.upstream_model,
                "messages": [{"role": "user", "content": "Reply with OK only."}],
                "max_tokens": 8,
                "temperature": 0,
            }
            if probe == "stream_usage":
                payload["stream"] = True
                payload["stream_options"] = {"include_usage": True}
            elif probe == "tools":
                payload["messages"][0]["content"] = "Call ping with value ok. Do not answer in prose."
                payload["tools"] = [
                    {
                        "type": "function",
                        "function": {
                            "name": "ping",
                            "description": "Return the supplied value.",
                            "parameters": {
                                "type": "object",
                                "properties": {"value": {"type": "string"}},
                                "required": ["value"],
                            },
                        },
                    }
                ]
                payload["tool_choice"] = "auto"
                payload["max_tokens"] = 48
            elif probe == "json":
                payload["messages"][0]["content"] = 'Return only this JSON object: {"ok":true}'
                payload["response_format"] = {"type": "json_object"}
                payload["max_tokens"] = 48

            if probe == "stream_usage":
                usage: dict = {}
                buffer = b""
                async with client.stream(
                    "POST",
                    cand.provider.chat_url,
                    json=payload,
                    headers=headers,
                    timeout=timeout,
                ) as resp:
                    status_code = resp.status_code
                    detail["rate_limit_headers"] = _upstream_headers(resp)
                    if resp.status_code >= 400:
                        raw = await _bounded_error_bytes(resp)
                        detail["error"] = raw[:500].decode("utf-8", "replace")
                    else:
                        async for chunk in resp.aiter_bytes():
                            buffer += chunk
                            while b"\n" in buffer:
                                line, buffer = buffer.split(b"\n", 1)
                                if len(line) <= MAX_SSE_EVENT_BYTES:
                                    usage = _extract_stream_usage(line, usage)
                            if len(buffer) > MAX_SSE_EVENT_BYTES:
                                buffer = b""
                            if len(usage) and any(
                                int(v or 0) > 0 for v in usage.values() if isinstance(v, (int, float))
                            ):
                                # Already enough to prove usage events are emitted.
                                break
                detail["usage"] = usage
                ok = (
                    status_code is not None
                    and status_code < 400
                    and any(int(v or 0) > 0 for v in usage.values() if isinstance(v, (int, float)))
                )
            else:
                resp = await client.post(cand.provider.chat_url, json=payload, headers=headers, timeout=timeout)
                status_code = resp.status_code
                detail["rate_limit_headers"] = _upstream_headers(resp)
                if resp.status_code >= 400:
                    detail["error"] = resp.text[:500]
                else:
                    try:
                        data = resp.json()
                    except Exception:
                        data = {}
                        detail["error"] = "upstream returned non-JSON response"
                    if probe == "chat":
                        ok = isinstance(data, dict) and bool(data.get("choices"))
                    elif probe == "tools":
                        try:
                            message = data["choices"][0].get("message") or {}
                        except (KeyError, IndexError, TypeError):
                            message = {}
                        calls = message.get("tool_calls") or message.get("function_call")
                        ok = bool(calls)
                        detail["tool_calls"] = calls or []
                    elif probe == "json":
                        text = _message_text(data).strip()
                        if text.startswith("```"):
                            text = text.strip("`")
                            if text.startswith("json"):
                                text = text[4:].strip()
                        try:
                            parsed = json.loads(text)
                            ok = isinstance(parsed, dict)
                        except Exception:
                            ok = False
                        detail["content_preview"] = text[:500]
                    if not ok and "error" not in detail:
                        detail["error"] = f"{probe} probe did not match the expected response shape"
        except httpx.TimeoutException:
            detail = {"error": "probe timed out"}
        except httpx.HTTPError as exc:
            detail = {"error": str(exc)[:500]}
        except Exception as exc:
            detail = {"error": str(exc)[:500]}
        return {
            "probe": probe,
            "ok": ok,
            "status_code": status_code,
            "latency_ms": round((time.perf_counter() - started) * 1000, 3),
            "detail": detail,
        }

    def _compat_view(rows: list[dict]) -> dict:
        routes: dict[tuple[str, str, str], dict] = {}
        for row in rows:
            key = (row["provider"], row["model"], row["upstream_model"])
            item = routes.setdefault(
                key,
                {
                    "provider": row["provider"],
                    "model": row["model"],
                    "upstream_model": row["upstream_model"],
                    "probes": {},
                    "capabilities": [],
                },
            )
            item["probes"][row["probe"]] = {
                "ok": row["ok"],
                "status_code": row["status_code"],
                "latency_ms": row["latency_ms"],
                "detail": row["detail"],
            }
        for item in routes.values():
            item["capabilities"] = sorted(
                {
                    _COMPAT_CAPABILITY_NAMES[name]
                    for name, result in item["probes"].items()
                    if result["ok"] and name in _COMPAT_CAPABILITY_NAMES
                }
            )
        return {
            "run_id": rows[-1]["run_id"] if rows else None,
            "tested_at": rows[-1]["ts"] if rows else None,
            "routes": list(routes.values()),
        }

    async def _cleanup_once() -> None:
        """Run one retention pass while retaining quota and accounting records."""
        nonlocal retention_future
        days = state.log_retention_days
        retention_status["enabled"] = bool(days and days > 0 and writer is not None)
        if not days or days <= 0 or writer is None:
            return
        cutoff = time.time() - days * 86400
        try:
            retention_future = asyncio.create_task(asyncio.to_thread(expire_before, writer, cutoff))
            result = await asyncio.shield(retention_future)
            retention_future = None
            retention_status.update(
                {
                    "last_run_at": time.time(),
                    "last_cutoff": cutoff,
                    **result,
                    "last_error": "",
                }
            )
            metrics.inc("polygate_retention_runs_total", {"status": "ok"})
            metrics.inc(
                "polygate_retention_rows_total",
                {"kind": "calls"},
                result["calls_deleted"],
            )
            metrics.inc(
                "polygate_retention_rows_total",
                {"kind": "request_bodies"},
                result["request_bodies_expired"],
            )
        except Exception as exc:
            retention_status["last_error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
            metrics.inc("polygate_retention_runs_total", {"status": "error"})
            _LOG.exception("request retention pass failed")

    async def _cleanup_loop():
        """Run bounded retention immediately after startup, then hourly."""
        while True:
            await _cleanup_once()
            await asyncio.sleep(3600)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        nonlocal client, store, reqlog, cost, compat_store, budget_ledger, writer, quota, retention_future
        client = httpx.AsyncClient(
            timeout=httpx.Timeout(120.0, connect=10.0),
            limits=httpx.Limits(max_connections=200, max_keepalive_connections=100),
            # A gateway must route provider calls deterministically and must
            # never leak provider credentials through a machine-wide proxy
            # discovered from Windows/desktop environment settings.
            trust_env=False,
        )
        if db_path:
            writer = BatchWriter(db_path)
            store = UsageStore(db_path, writer=writer)
            reqlog = RequestLog(db_path, writer=writer)
            cost = CostTracker(db_path, writer=writer)
            budget_ledger = BudgetLedger(db_path, writer=writer)
        compat_store = CompatibilityStore(db_path, writer=writer)
        quota = QuotaChecker(
            limiter=state.limiter,
            store=reqlog,
            cost=cost,
            budget=budget_ledger,
            billing_timezone=state.billing_timezone,
        )
        if demo_enabled:
            seed_demo_history(store, reqlog, cost)
        health_task = asyncio.create_task(_health_loop())
        cleanup_task = asyncio.create_task(_cleanup_loop()) if db_path else None
        try:
            yield
        finally:
            for task in (health_task, cleanup_task):
                if task is None:
                    continue
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    pass
            if retention_future is not None:
                try:
                    await asyncio.shield(retention_future)
                except Exception:
                    pass
                retention_future = None
            await client.aclose()
            client = None
            if writer is not None:
                writer.close()
            if budget_ledger is not None:
                budget_ledger.close()
            for obj in (store, reqlog, cost, compat_store):
                if obj is not None:
                    obj.close()
            store = reqlog = cost = compat_store = budget_ledger = None
            writer = None
            quota = None
            config_store.close()
            client_key_store.close()
            secret_store.close()
            governance_store.close()
            if demo_upstream is not None:
                demo_upstream.close()
            if demo_temp_dir is not None:
                demo_temp_dir.cleanup()

    app = FastAPI(
        title="polygate",
        description="国产大模型统一 API 网关（OpenAI 兼容）",
        version=__version__,
        lifespan=lifespan,
    )
    app.mount("/admin/assets", StaticFiles(directory=str(WEB_DIR)), name="admin-assets")
    app.state.demo_enabled = demo_enabled
    app.state.schema_upgrade = schema_upgrade

    # ---------- 全局中间件：请求 ID + 请求体大小限制 ----------
    class _RequestContextMiddleware:
        """Pure ASGI middleware so streaming disconnects propagate correctly.

        ``BaseHTTPMiddleware`` cannot reliably preserve downstream disconnect
        cancellation for an in-progress SSE response.  Keeping this layer in
        ASGI also avoids buffering response chunks through an extra queue.
        """

        def __init__(self, asgi_app):
            self.app = asgi_app

        async def __call__(self, scope, receive, send):
            if scope.get("type") != "http":
                await self.app(scope, receive, send)
                return

            req_id = uuid.uuid4().hex
            scope.setdefault("state", {})["polygate_req_id"] = req_id
            started = time.perf_counter()
            method = str(scope.get("method") or "")
            path = str(scope.get("path") or "")
            body_limit = MAX_AUDIO_BYTES if path.startswith("/v1/audio/") else MAX_REQUEST_BYTES
            received = 0
            status_code = 500
            response_started = False
            request_headers = {
                key.decode("latin-1").lower(): value.decode("latin-1")
                for key, value in scope.get("headers") or []
            }
            client = scope.get("client") or ("", 0)

            async def bounded_receive():
                nonlocal received
                message = await receive()
                if message.get("type") == "http.request":
                    received += len(message.get("body", b""))
                    if received > body_limit:
                        raise RequestTooLarge()
                return message

            async def send_with_headers(message):
                nonlocal response_started, status_code
                if message.get("type") == "http.response.start":
                    response_started = True
                    status_code = int(message.get("status", 500))
                    headers = list(message.get("headers") or [])
                    lower_names = {key.lower() for key, _ in headers}
                    if b"x-request-id" not in lower_names:
                        headers.append((b"x-request-id", req_id.encode("ascii")))
                    if path.startswith("/admin/assets/") and b"cache-control" not in lower_names:
                        headers.append((b"cache-control", b"no-cache"))
                    message = {**message, "headers": headers}
                await send(message)

            async def reject_too_large():
                nonlocal status_code, response_started
                status_code = 413
                payload = json.dumps(
                    _error_body(
                        f"request body too large (limit {body_limit} bytes)",
                        "invalid_request_error",
                        "request_too_large",
                    ),
                    ensure_ascii=False,
                ).encode("utf-8")
                if not response_started:
                    await send(
                        {
                            "type": "http.response.start",
                            "status": 413,
                            "headers": [
                                (b"content-type", b"application/json"),
                                (b"content-length", str(len(payload)).encode("ascii")),
                                (b"x-request-id", req_id.encode("ascii")),
                            ],
                        }
                    )
                    await send({"type": "http.response.body", "body": payload, "more_body": False})

            try:
                content_length = request_headers.get("content-length")
                if content_length:
                    try:
                        too_large = int(content_length) > body_limit
                    except ValueError:
                        too_large = False
                    if too_large:
                        await reject_too_large()
                        return
                await self.app(scope, bounded_receive, send_with_headers)
            except RequestTooLarge:
                await reject_too_large()
            finally:
                client_lease = scope.get("state", {}).pop("polygate_client_concurrency", None)
                if client_lease and quota is not None:
                    policy, quota_key = client_lease
                    quota.release_concurrency(policy, quota_key)
                access_log(
                    request_id=req_id,
                    method=method,
                    path=path,
                    status_code=status_code,
                    latency_ms=(time.perf_counter() - started) * 1000.0,
                    client_ip=str(client[0] or ""),
                    user_agent=request_headers.get("user-agent", ""),
                )

    app.add_middleware(_RequestContextMiddleware)

    # ---------- 全局异常处理：统一 OpenAI 兼容错误体 + X-Request-ID ----------
    @app.exception_handler(GatewayError)
    async def _gateway_error_handler(request: Request, exc: GatewayError):
        """把 GatewayError 渲染成 OpenAI 兼容错误体，并补齐 X-Request-ID。

        这样「上游 400 就回 400」「被限流就回 429」等语义能真正到达客户端，
        而不是一律变成 502。
        """
        # 优先复用本次请求已经生成过的 req_id，保证客户端拿到的 ID 能对上请求日志
        req_id = getattr(request.state, "polygate_req_id", None) or uuid.uuid4().hex
        return _gateway_error_response(exc, req_id)

    @app.exception_handler(RequestValidationError)
    async def _validation_error_handler(request: Request, exc: RequestValidationError):
        """Render FastAPI validation failures as OpenAI-compatible errors."""
        req_id = getattr(request.state, "polygate_req_id", None) or uuid.uuid4().hex
        errors = exc.errors()
        first = errors[0] if errors else {}
        location = [str(part) for part in first.get("loc", ()) if part != "body"]
        param = ".".join(location) or None
        error_code = first.get("type") or "invalid_value"
        code = "missing_required_parameter" if error_code == "missing" else "invalid_value"
        payload = {"error": {"message": str(first.get("msg") or "Invalid request"), "type": "invalid_request_error"}}
        if param:
            payload["error"]["param"] = param
        payload["error"]["code"] = code
        return Response(
            content=json.dumps(payload, ensure_ascii=False),
            status_code=422,
            media_type="application/json",
            headers={"X-Request-ID": req_id},
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http_error_handler(request: Request, exc: StarletteHTTPException):
        """把 FastAPI/Starlette 的 HTTPException 也统一成 OpenAI 错误体格式。

        注意 404（未知路由）与 422（参数校验失败）也统一格式，
        OpenAI SDK 才能识别成正确的错误类型。
        """
        detail = exc.detail
        message = detail if isinstance(detail, str) else str(detail)
        headers = dict(getattr(exc, "headers", None) or {})
        req_id = getattr(request.state, "polygate_req_id", None)
        if req_id:
            headers["X-Request-ID"] = req_id
        payload = _error_body(message, default_error_type(exc.status_code))
        return Response(
            content=json.dumps(payload, ensure_ascii=False),
            status_code=exc.status_code,
            media_type="application/json",
            headers=headers,
        )

    # ---------- 鉴权与客户端治理 ----------
    def _resolve_client(request: Request, snapshot=None) -> tuple[str, object | None]:
        """Resolve a virtual key by hash, then fall back to the gateway key."""
        auth_header = request.headers.get("authorization", "")
        snapshot = snapshot or state.current
        token = auth_header[7:].strip() if auth_header.lower().startswith("bearer ") else ""
        pol = snapshot.client_keys.get(hash_client_key(token)) if token else None
        if pol is not None:
            if pol.expires_at is not None and pol.expires_at <= time.time():
                raise HTTPException(status_code=401, detail="gateway api key expired")
            client_key_store.touch(pol.id)
            return pol.name or pol.key_prefix or "client", pol
        gw = snapshot.gateway_key
        if not gw:
            return "default", None
        if hmac.compare_digest(auth_header, f"Bearer {gw}"):
            return "default", None
        raise HTTPException(status_code=401, detail="invalid gateway api key")

    def _alert(event: str, message: str) -> None:
        if state.alerter is not None:
            state.alerter.notify(event, event, message)

    async def _enforce_client(
        client_name: str,
        policy,
        model: str,
        snapshot=None,
        payload: dict | None = None,
        *,
        completion_is_relevant: bool = True,
        request: Request | None = None,
    ) -> dict | None:
        """Enforce model, RPM/TPM, concurrency, quota and budget policy."""
        snapshot = snapshot or state.current
        if policy is None or quota is None:
            return None
        quota_key = policy.quota_key or client_name
        reason = quota.check_model(policy, model)
        if reason:
            _alert("quota_exceeded", f"客户端 {client_name}: {reason}")
            raise GatewayError(403, reason, error_type="invalid_request_error")
        limiter = snapshot.limiter
        if isinstance(limiter, RateLimiter):
            reason = quota.check_rpm(policy, quota_key, limiter)
        else:
            reason = await asyncio.to_thread(quota.check_rpm, policy, quota_key, limiter)
        if reason:
            _alert("quota_exceeded", f"客户端 {client_name}: {reason}")
            raise GatewayError(429, reason, error_type="rate_limit_error")
        if policy.tpm and policy.tpm > 0:
            if isinstance(limiter, RateLimiter):
                reason = quota.check_tpm(
                    policy,
                    quota_key,
                    payload,
                    snapshot.budget,
                    completion_is_relevant=completion_is_relevant,
                    limiter=limiter,
                )
            else:
                reason = await asyncio.to_thread(
                    quota.check_tpm,
                    policy,
                    quota_key,
                    payload,
                    snapshot.budget,
                    completion_is_relevant=completion_is_relevant,
                    limiter=limiter,
                )
            if reason:
                _alert("quota_exceeded", f"客户端 {client_name}: {reason}")
                raise GatewayError(429, reason, error_type="rate_limit_error")
        if not quota.acquire_concurrency(policy, quota_key):
            reason = f"client concurrency limit exceeded ({policy.max_concurrency})"
            _alert("quota_exceeded", f"客户端 {client_name}: {reason}")
            raise GatewayError(429, reason, error_type="rate_limit_error")
        if request is not None and policy.max_concurrency > 0:
            # The pure-ASGI middleware releases this only after a normal or
            # streaming response has fully left the application.
            request.scope.setdefault("state", {})["polygate_client_concurrency"] = (
                policy,
                quota_key,
            )
        reason = await asyncio.to_thread(quota.reserve, policy, quota_key, limiter)
        limiter_health = (
            limiter.health_snapshot()
            if hasattr(limiter, "health_snapshot")
            else None
        )
        if limiter_health is not None and not limiter_health.get("available", True):
            _alert(
                "quota_backend_degraded",
                f"quota backend {limiter_health.get('backend', 'unknown')} unavailable; "
                "request used local fallback counters",
            )
        if reason:
            _alert("quota_exceeded", f"客户端 {client_name}: {reason}")
            raise GatewayError(
                403 if "budget" in reason else 429,
                reason,
                error_type="insufficient_quota" if "budget" in reason else "rate_limit_error",
            )
        try:
            logical_id = uuid.uuid4().hex
            route_prices = [
                route.pricing for route in snapshot.router.routes_for(model)
            ]
            reserve_pricing = worst_case_pricing(
                snapshot.pricing,
                model,
                route_prices,
            )
            reason, ticket, _ = await asyncio.to_thread(
                quota.reserve_budget,
                policy,
                quota_key,
                model,
                payload or {},
                reserve_pricing,
                snapshot.budget,
                completion_is_relevant=completion_is_relevant,
                logical_id=logical_id,
            )
        except Exception:
            _alert("budget_ledger_error", f"客户端 {client_name}: 预算账本不可用")
            raise GatewayError(503, "budget ledger unavailable", error_type="service_unavailable") from None
        if reason:
            _alert("quota_exceeded", f"客户端 {client_name}: {reason}")
            raise GatewayError(403, reason, error_type="insufficient_quota")
        if ticket is not None:
            ticket["logical_id"] = logical_id
        return ticket

    def _record_circuit_failure(circuit, provider_name: str) -> None:
        """记录一次 Provider 熔断失败，并在熔断首次打开时告警。"""
        was_open = circuit.snapshot()["state"] == "open"
        circuit.record_failure()
        if not was_open and circuit.snapshot()["state"] == "open":
            _alert("circuit_open", f"Provider {provider_name} 熔断已打开")

    def _admin_identity(request: Request) -> AdminIdentity:
        key = state.admin_key
        header = request.headers.get("authorization", "")
        if key and hmac.compare_digest(header, f"Bearer {key}"):
            return AdminIdentity("admin-key", "owner", "key")
        session_token = request.cookies.get(_ADMIN_SESSION_COOKIE, "")
        if session_token:
            resolved = governance_store.resolve_session(session_token)
            if resolved:
                identity, _ = resolved
                return identity
        # Development compatibility: an explicitly empty key keeps local-only
        # setups usable. Production security mode rejects that configuration.
        if not key and not governance_store.user_count():
            return AdminIdentity("local-open", "owner", "open")
        raise HTTPException(status_code=401, detail="invalid admin credentials")

    def _check_admin(request: Request, minimum: str = "viewer") -> AdminIdentity:
        identity = _admin_identity(request)
        if identity.method == "session" and request.method not in {"GET", "HEAD", "OPTIONS"}:
            csrf = request.headers.get("x-csrf-token", "")
            session_token = request.cookies.get(_ADMIN_SESSION_COOKIE, "")
            if not governance_store.csrf_valid(session_token, csrf):
                raise HTTPException(status_code=403, detail="invalid csrf token")
        if not identity.allows(minimum):
            raise HTTPException(status_code=403, detail=f"{minimum} role required")
        request.state.admin_identity = identity
        return identity

    def _may_view_request_bodies(identity: AdminIdentity) -> bool:
        return identity.allows(state.current.body_view_role)

    def _redact_request_bodies(entry: dict) -> dict:
        redacted = dict(entry)
        if "request" in redacted:
            redacted["request"] = None
        if "response" in redacted:
            redacted["response"] = None
        if "error" in redacted:
            redacted["error"] = None
            redacted["error_redacted"] = True
        if isinstance(redacted.get("attempts"), list):
            redacted["attempts"] = [
                _redact_request_bodies(item) if isinstance(item, dict) else item
                for item in redacted["attempts"]
            ]
        redacted["body_redacted"] = True
        redacted["body_view_role"] = state.current.body_view_role
        return redacted

    def _audit(
        request: Request,
        action: str,
        *,
        resource: str = "",
        outcome: str = "ok",
        before_hash: str = "",
        after_hash: str = "",
        detail: dict | None = None,
    ) -> None:
        identity = getattr(request.state, "admin_identity", None)
        governance_store.audit(
            identity,
            action,
            resource=resource,
            outcome=outcome,
            ip=request.client.host if request.client else "",
            user_agent=request.headers.get("user-agent", ""),
            before_hash=before_hash,
            after_hash=after_hash,
            detail=detail,
        )

    # ---------- 上游转发 ----------
    async def _forward_nonstream(
        cand: Candidate, payload: dict, model_name: str, url: str, ctx: dict, log_request=None
    ) -> JSONResponse:
        # 每次上游尝试生成独立 req_id，避免多候选重试时日志 req_id 冲突
        ctx["req_id"] = uuid.uuid4().hex
        ctx["route_pricing"] = dict(cand.route_pricing)
        ctx["delivery_state"] = "not_sent"
        await _bind_budget_attempt(ctx.get("budget_ticket"), ctx, cand.provider_name)
        start = time.time()
        headers = cand.provider.headers(cand.api_key)
        key_label = mask_key(cand.api_key)
        client_name = ctx.get("client", "")
        budget_ticket = ctx.get("budget_ticket")
        request_for_log = log_request if log_request is not None else payload
        ctx["billing_units"] = _billing_units(ctx.get("endpoint", ""), request_for_log)
        try:
            upstream_request = client.build_request(
                "POST",
                url,
                json=payload,
                headers=headers,
                timeout=_timeout_for(cand.provider),
            )
            resp = await client.send(upstream_request, stream=True)
            ctx["delivery_state"] = "response_started"
        except httpx.HTTPError as exc:
            ctx["delivery_state"] = _delivery_state_for_error(exc)
            await _record_stats(
                model_name,
                cand.provider_name,
                "error",
                key_label=key_label,
                client=client_name,
                budget_ticket=budget_ticket,
                ctx=ctx,
            )
            await _log_request(
                ctx,
                cand.provider_name,
                model_name,
                key_label,
                "error",
                None,
                0.0,
                request_for_log,
                None,
                str(exc),
                upstream_model=cand.upstream_model,
            )
            raise UpstreamError(
                None,
                str(exc),
                delivery_state=ctx["delivery_state"],
            ) from exc

        latency = (time.time() - start) * 1000
        if resp.status_code >= 400:
            raw = await _bounded_error_bytes(resp)
            await resp.aclose()
            error_text = raw[:500].decode("utf-8", "replace")
            await _record_stats(
                model_name,
                cand.provider_name,
                "error",
                latency_ms=latency,
                key_label=key_label,
                client=client_name,
                budget_ticket=budget_ticket,
                ctx=ctx,
            )
            await _log_request(
                ctx,
                cand.provider_name,
                model_name,
                key_label,
                "error",
                resp.status_code,
                latency,
                request_for_log,
                None,
                error_text,
                upstream_model=cand.upstream_model,
            )
            # 保留上游原始 body 与响应头：4xx 才能原样回传给客户端，
            # Retry-After / ratelimit-* 也才能透传出去。
            raise UpstreamError(
                resp.status_code,
                error_text,
                body=raw,
                headers=_upstream_headers(resp),
                delivery_state=ctx["delivery_state"],
            )

        limit = int(ctx.get("max_response_bytes") or 0)
        declared_length = resp.headers.get("content-length")
        if limit > 0 and declared_length:
            try:
                declared = int(declared_length)
            except (TypeError, ValueError):
                declared = 0
            if declared > limit:
                await resp.aclose()
                ctx["delivery_state"] = "outcome_unknown"
                msg = f"upstream response exceeds client limit ({declared}/{limit} bytes)"
                await _record_stats(
                    model_name,
                    cand.provider_name,
                    "error",
                    latency_ms=(time.time() - start) * 1000,
                    key_label=key_label,
                    client=client_name,
                    budget_ticket=budget_ticket,
                    ctx=ctx,
                )
                await _log_request(
                    ctx,
                    cand.provider_name,
                    model_name,
                    key_label,
                    "error",
                    502,
                    (time.time() - start) * 1000,
                    request_for_log,
                    None,
                    msg,
                    upstream_model=cand.upstream_model,
                )
                raise GatewayError(
                    502,
                    msg,
                    error_type="api_error",
                    code="upstream_response_too_large",
                )
        try:
            raw = await _read_limited_response(resp, limit)
        except UpstreamResponseTooLarge:
            await resp.aclose()
            ctx["delivery_state"] = "outcome_unknown"
            msg = f"upstream response exceeded the {limit}-byte client limit"
            await _record_stats(
                model_name,
                cand.provider_name,
                "error",
                latency_ms=(time.time() - start) * 1000,
                key_label=key_label,
                client=client_name,
                budget_ticket=budget_ticket,
                ctx=ctx,
            )
            await _log_request(
                ctx,
                cand.provider_name,
                model_name,
                key_label,
                "error",
                502,
                (time.time() - start) * 1000,
                request_for_log,
                None,
                msg,
                upstream_model=cand.upstream_model,
            )
            raise GatewayError(
                502,
                msg,
                error_type="api_error",
                code="upstream_response_too_large",
            ) from None
        except httpx.HTTPError as exc:
            await resp.aclose()
            ctx["delivery_state"] = "outcome_unknown"
            msg = f"upstream response body read failed: {exc}"
            await _record_stats(
                model_name,
                cand.provider_name,
                "error",
                latency_ms=(time.time() - start) * 1000,
                key_label=key_label,
                client=client_name,
                budget_ticket=budget_ticket,
                ctx=ctx,
            )
            await _log_request(
                ctx,
                cand.provider_name,
                model_name,
                key_label,
                "error",
                502,
                (time.time() - start) * 1000,
                request_for_log,
                None,
                msg,
                upstream_model=cand.upstream_model,
            )
            raise GatewayError(
                502,
                "upstream outcome unknown; automatic retry was suppressed",
                error_type="api_error",
                code="upstream_outcome_unknown",
            ) from exc
        await resp.aclose()
        latency = (time.time() - start) * 1000

        try:
            data = json.loads(raw)
        except Exception as exc:
            # A 2xx means the provider accepted and executed the request.  An
            # empty/truncated JSON body therefore does not prove that no work
            # happened; retrying another route can duplicate completion or
            # billing.  Keep the response-started state, but suppress retry.
            ctx["delivery_state"] = "outcome_unknown"
            msg = (
                f"upstream returned non-JSON response with status {resp.status_code}: "
                f"{raw[:200].decode('utf-8', 'replace')}"
            )
            await _record_stats(
                model_name,
                cand.provider_name,
                "error",
                latency_ms=latency,
                key_label=key_label,
                client=client_name,
                budget_ticket=budget_ticket,
                ctx=ctx,
            )
            await _log_request(
                ctx,
                cand.provider_name,
                model_name,
                key_label,
                "error",
                502,
                latency,
                request_for_log,
                None,
                msg,
                upstream_model=cand.upstream_model,
            )
            raise UpstreamError(
                502,
                msg,
                delivery_state=ctx["delivery_state"],
            ) from exc

        prompt, completion = _usage_from_payload(data)
        ctx["billing_units"] = _billing_units(
            ctx.get("endpoint", ""), request_for_log, data
        )
        await _record_stats(
            model_name,
            cand.provider_name,
            "ok",
            prompt=prompt,
            completion=completion,
            latency_ms=latency,
            key_label=key_label,
            client=client_name,
            budget_ticket=budget_ticket,
            ctx=ctx,
            cached_prompt_tokens=_cached_tokens_from_payload(data),
        )
        await _log_request(
            ctx,
            cand.provider_name,
            model_name,
            key_label,
            "ok",
            200,
            latency,
            request_for_log,
            data,
            None,
            upstream_model=cand.upstream_model,
        )

        headers_out = _upstream_headers(resp)
        headers_out["X-Request-ID"] = ctx["req_id"]
        headers_out["X-Polygate-Provider"] = _header_text(cand.provider_name)
        headers_out["X-Polygate-Upstream-Model"] = _header_text(cand.upstream_model)
        # 直接透传上游原始字节，避免「解析成 dict 再重新序列化」的双重开销
        return Response(content=raw, media_type="application/json", headers=headers_out)

    async def _stream(
        cand: Candidate,
        payload: dict,
        model_name: str,
        ctx: dict,
        log_request=None,
        *,
        url: str | None = None,
    ) -> StreamingResponse:
        # 每次上游尝试生成独立 req_id，避免多候选重试时日志 req_id 冲突
        ctx["req_id"] = uuid.uuid4().hex
        ctx["route_pricing"] = dict(cand.route_pricing)
        ctx["delivery_state"] = "not_sent"
        await _bind_budget_attempt(ctx.get("budget_ticket"), ctx, cand.provider_name)
        start = time.time()
        headers = cand.provider.headers(cand.api_key)
        key_label = mask_key(cand.api_key)
        client_name = ctx.get("client", "")
        budget_ticket = ctx.get("budget_ticket")
        request_for_log = log_request if log_request is not None else payload
        ctx["billing_units"] = _billing_units(ctx.get("endpoint", ""), request_for_log)

        async def _send(payload_to_send: dict):
            req = client.build_request(
                "POST",
                url or cand.provider.chat_url,
                json=payload_to_send,
                headers=headers,
                timeout=_timeout_for(cand.provider),
            )
            return await client.send(req, stream=True)

        try:
            resp = await _send(payload)
            ctx["delivery_state"] = "response_started"
        except httpx.HTTPError as exc:
            ctx["delivery_state"] = _delivery_state_for_error(exc)
            await _record_stats(
                model_name,
                cand.provider_name,
                "error",
                key_label=key_label,
                client=client_name,
                budget_ticket=budget_ticket,
                ctx=ctx,
            )
            await _log_request(
                ctx,
                cand.provider_name,
                model_name,
                key_label,
                "error",
                None,
                0.0,
                request_for_log,
                None,
                str(exc),
                upstream_model=cand.upstream_model,
            )
            raise UpstreamError(
                None,
                str(exc),
                delivery_state=ctx["delivery_state"],
            ) from exc

        # 部分厂商（DashScope/GLM 等）不接受 stream_options，返回 400 时去掉后重试一次
        if resp.status_code == 400 and payload.get("stream_options"):
            await resp.aclose()
            retry_payload = {k: v for k, v in payload.items() if k != "stream_options"}
            ctx["delivery_state"] = "not_sent"
            try:
                resp = await _send(retry_payload)
                ctx["delivery_state"] = "response_started"
            except httpx.HTTPError as exc:
                ctx["delivery_state"] = _delivery_state_for_error(exc)
                await _record_stats(
                    model_name,
                    cand.provider_name,
                    "error",
                    key_label=key_label,
                    client=client_name,
                    budget_ticket=budget_ticket,
                    ctx=ctx,
                )
                await _log_request(
                    ctx,
                    cand.provider_name,
                    model_name,
                    key_label,
                    "error",
                    None,
                    0.0,
                    request_for_log,
                    None,
                    str(exc),
                    upstream_model=cand.upstream_model,
                )
                raise UpstreamError(
                    None,
                    str(exc),
                    delivery_state=ctx["delivery_state"],
                ) from exc

        if resp.status_code >= 400:
            raw = await _bounded_error_bytes(resp)
            await resp.aclose()
            latency = (time.time() - start) * 1000
            await _record_stats(
                model_name,
                cand.provider_name,
                "error",
                latency_ms=latency,
                key_label=key_label,
                client=client_name,
                budget_ticket=budget_ticket,
                ctx=ctx,
            )
            await _log_request(
                ctx,
                cand.provider_name,
                model_name,
                key_label,
                "error",
                resp.status_code,
                latency,
                request_for_log,
                None,
                raw[:500].decode("utf-8", "replace"),
                upstream_model=cand.upstream_model,
            )
            raise UpstreamError(
                resp.status_code,
                raw[:500].decode("utf-8", "replace"),
                body=raw,
                headers=_upstream_headers(resp),
                delivery_state=ctx["delivery_state"],
            )

        usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        buffer = bytearray()
        outcome_holder: dict[str, object] = {}
        disconnect_event = asyncio.Event()
        outcome_holder["disconnect_event"] = disconnect_event
        stream_deadline = float(
            ctx.get("deadline_monotonic") or time.monotonic() + state.total_timeout
        )

        async def _finalize_disconnect() -> None:
            """Persist a client disconnect even if ASGI only reports it on send."""
            if outcome_holder.get("disconnect_finalized"):
                return
            outcome_holder["disconnect_finalized"] = True
            terminal_state = "client_disconnected"
            stream_error = "client disconnected before stream completion"
            ctx["terminal_state"] = terminal_state
            if outcome_holder.get("request_logged"):
                if reqlog is None:
                    return
                original = dict(outcome_holder.get("stream_log_response") or {})
                corrected = {**original, "terminal_state": terminal_state}
                await asyncio.to_thread(
                    reqlog.update_terminal,
                    ctx["req_id"],
                    status="error",
                    delivery_state=ctx.get("delivery_state", "response_started"),
                    error=stream_error,
                    response=corrected,
                    latency_ms=(time.time() - start) * 1000.0,
                )
                metrics.inc("polygate_stream_terminal_total", {"state": terminal_state})
                return

            finalize_outcome = outcome_holder.get("callback")
            if callable(finalize_outcome):
                finalize_outcome(terminal_state)
            await resp.aclose()
            latency = (time.time() - start) * 1000.0
            _, stats_persisted = await _record_stats(
                model_name,
                cand.provider_name,
                "error",
                prompt=int(usage.get("prompt_tokens", 0)),
                completion=int(usage.get("completion_tokens", 0)),
                latency_ms=latency,
                key_label=key_label,
                client=client_name,
                budget_ticket=budget_ticket,
                ctx=ctx,
                billable=True,
                cached_prompt_tokens=int(usage.get("cached_tokens", 0) or 0),
            )
            response_log = {
                "stream": True,
                "usage": dict(usage),
                "terminal_state": terminal_state,
            }
            request_persisted = await _log_request(
                ctx,
                cand.provider_name,
                model_name,
                key_label,
                "error",
                200,
                latency,
                request_for_log,
                response_log,
                stream_error,
                upstream_model=cand.upstream_model,
            )
            outcome_holder["stream_log_response"] = response_log
            outcome_holder["request_logged"] = bool(request_persisted)
            if not stats_persisted or not request_persisted:
                metrics.inc("polygate_stream_terminal_total", {"state": "persistence_error"})
            else:
                metrics.inc("polygate_stream_terminal_total", {"state": terminal_state})

        outcome_holder["disconnect_finalizer"] = _finalize_disconnect

        async def gen():
            nonlocal usage
            terminal_state = "incomplete"
            stream_error: str | None = None
            terminal_event: bytes | None = None
            error_event: bytes | None = None
            pending_exception: BaseException | None = None
            pending_read: asyncio.Task | None = None
            bytes_sent = 0
            max_bytes = int(ctx.get("max_response_bytes") or 0)
            endpoint = str(ctx.get("endpoint") or "")
            heartbeat_interval = min(
                15.0,
                max(0.1, float(ctx.get("total_timeout") or 15.0) / 20.0),
            )
            try:
                response_iter = resp.aiter_bytes()
                while True:
                    remaining = stream_deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError
                    try:
                        if pending_read is None:
                            pending_read = asyncio.create_task(anext(response_iter))
                        done, _ = await asyncio.wait(
                            {pending_read},
                            timeout=min(remaining, heartbeat_interval),
                        )
                        if not done:
                            if remaining <= heartbeat_interval:
                                raise TimeoutError
                            # SSE comments are protocol-neutral but force the
                            # ASGI send path to observe a downstream closure.
                            yield b": keep-alive\n\n"
                            continue
                        chunk = pending_read.result()
                        pending_read = None
                    except StopAsyncIteration:
                        break
                    bytes_sent += len(chunk)
                    if max_bytes > 0 and bytes_sent > max_bytes:
                        raise GatewayError(
                            502,
                            f"upstream stream exceeded the {max_bytes}-byte response limit",
                            error_type="api_error",
                            code="upstream_response_too_large",
                        )
                    buffer.extend(chunk)
                    if len(buffer) > MAX_SSE_EVENT_BYTES and b"\n\n" not in buffer and b"\r\n\r\n" not in buffer:
                        raise GatewayError(
                            502,
                            "upstream SSE event exceeded size limit",
                            error_type="api_error",
                            code="invalid_stream",
                        )
                    while (event := _pop_sse_event(buffer)) is not None:
                        if len(event) > MAX_SSE_EVENT_BYTES:
                            raise GatewayError(
                                502,
                                "upstream SSE event exceeded size limit",
                                error_type="api_error",
                                code="invalid_stream",
                            )
                        for line in event.splitlines():
                            usage = _extract_stream_usage(line, usage)
                        state_for_event = _stream_terminal_state(event, endpoint)
                        if state_for_event is not None:
                            terminal_state = state_for_event
                            terminal_event = event
                            if state_for_event != "done":
                                stream_error = f"upstream stream terminal: {state_for_event}"
                            raise StopAsyncIteration
                        yield event
                else:
                    pass
                if buffer and terminal_state == "incomplete":
                    for line in bytes(buffer).splitlines():
                        usage = _extract_stream_usage(line, usage)
                    state_for_event = _stream_terminal_state(bytes(buffer), endpoint)
                    if state_for_event is not None:
                        terminal_state = state_for_event
                        terminal_event = bytes(buffer)
                        if state_for_event != "done":
                            stream_error = f"upstream stream terminal: {state_for_event}"
                    buffer.clear()
                if terminal_state == "incomplete":
                    terminal_state = "protocol_error"
                    stream_error = "upstream stream ended without an explicit terminal event"
                    error_event = _stream_gateway_error_event(
                        stream_error,
                        code="invalid_stream",
                    )
            except StopAsyncIteration:
                # Terminal event detected. Its bytes are emitted only after
                # accounting and request metadata have committed successfully.
                pass
            except (asyncio.CancelledError, GeneratorExit) as exc:
                if disconnect_event.is_set():
                    terminal_state = "client_disconnected"
                    stream_error = "client disconnected"
                else:
                    terminal_state = "cancelled"
                    stream_error = "stream generation cancelled"
                pending_exception = exc
            except TimeoutError:
                terminal_state = "timeout"
                stream_error = "total request deadline exceeded"
                error_event = _stream_gateway_error_event(
                    stream_error,
                    code="request_timeout",
                    error_type="service_unavailable",
                )
            except Exception as exc:
                terminal_state = "upstream_error"
                stream_error = str(exc) or type(exc).__name__
                code = getattr(exc, "code", None) or "invalid_stream"
                error_event = _stream_gateway_error_event(
                    stream_error,
                    code=str(code),
                )
            finally:
                if pending_read is not None and not pending_read.done():
                    pending_read.cancel()
                    await asyncio.gather(pending_read, return_exceptions=True)
                await resp.aclose()

            if outcome_holder.get("disconnect_finalized"):
                if pending_exception is not None:
                    raise pending_exception
                return

            latency = (time.time() - start) * 1000
            upstream_terminal_state = terminal_state
            finalize_outcome = outcome_holder.get("callback")
            if callable(finalize_outcome):
                finalize_outcome(upstream_terminal_state)
            status = "ok" if terminal_state == "done" else "error"
            ctx["terminal_state"] = terminal_state
            _, stats_persisted = await _record_stats(
                model_name,
                cand.provider_name,
                status,
                prompt=usage["prompt_tokens"],
                completion=usage["completion_tokens"],
                latency_ms=latency,
                key_label=key_label,
                client=client_name,
                budget_ticket=budget_ticket,
                ctx=ctx,
                billable=True,
                cached_prompt_tokens=int(usage.get("cached_tokens", 0) or 0),
            )
            request_persisted = await _log_request(
                ctx,
                cand.provider_name,
                model_name,
                key_label,
                status,
                200,
                latency,
                request_for_log,
                stream_log_response := {
                    "stream": True,
                    "usage": usage,
                    "terminal_state": terminal_state,
                    "bytes": bytes_sent,
                },
                stream_error,
                upstream_model=cand.upstream_model,
            )
            if not stats_persisted or not request_persisted:
                terminal_state = "persistence_error"
                stream_error = "stream completed but durable request/cost persistence failed"
                error_event = _stream_gateway_error_event(
                    stream_error,
                    code="persistence_failed",
                    error_type="service_unavailable",
                )
                terminal_event = None
                metrics.inc(
                    "polygate_stream_terminal_total",
                    {"state": terminal_state},
                )
            else:
                metrics.inc("polygate_stream_terminal_total", {"state": terminal_state})
            outcome_holder["stream_log_response"] = stream_log_response
            outcome_holder["request_logged"] = bool(request_persisted)

            if pending_exception is not None:
                raise pending_exception
            if terminal_state == "done" and terminal_event is not None:
                yield terminal_event
            elif terminal_event is not None:
                yield terminal_event
            elif error_event is not None:
                yield error_event

        headers_out = _upstream_headers(resp)
        headers_out["X-Request-ID"] = ctx["req_id"]
        headers_out["X-Polygate-Provider"] = _header_text(cand.provider_name)
        headers_out["X-Polygate-Upstream-Model"] = _header_text(cand.upstream_model)
        response = _DisconnectAwareStreamingResponse(
            gen(),
            media_type="text/event-stream",
            headers=headers_out,
            disconnect_event=disconnect_event,
            outcome_holder=outcome_holder,
        )
        response._polygate_deferred_outcome = True
        response._polygate_outcome_holder = outcome_holder
        return response

    async def _forward_transcription(
        cand: Candidate,
        model_name: str,
        content: bytes,
        filename: str,
        content_type: str,
        extra: dict,
        ctx: dict,
        *,
        url: str | None = None,
    ) -> JSONResponse:
        # 每次上游尝试生成独立 req_id，避免多候选重试时日志 req_id 冲突
        ctx["req_id"] = uuid.uuid4().hex
        ctx["route_pricing"] = dict(cand.route_pricing)
        ctx["delivery_state"] = "not_sent"
        await _bind_budget_attempt(ctx.get("budget_ticket"), ctx, cand.provider_name)
        start = time.time()
        key_label = mask_key(cand.api_key)
        client_name = ctx.get("client", "")
        budget_ticket = ctx.get("budget_ticket")
        headers = {}
        if cand.api_key:
            headers["Authorization"] = f"Bearer {cand.api_key}"
        payload_data = {**extra, "model": cand.upstream_model}
        files = {"file": (filename, content, content_type)}
        request_for_log = {**extra, "model": model_name}
        ctx["billing_units"] = {"requests": 1.0}
        try:
            upstream_request = client.build_request(
                "POST",
                url or cand.provider.transcriptions_url,
                data=payload_data,
                files=files,
                headers=headers,
                timeout=_timeout_for(cand.provider),
            )
            resp = await client.send(upstream_request, stream=True)
            ctx["delivery_state"] = "response_started"
        except httpx.HTTPError as exc:
            ctx["delivery_state"] = _delivery_state_for_error(exc)
            await _record_stats(
                model_name,
                cand.provider_name,
                "error",
                key_label=key_label,
                client=client_name,
                budget_ticket=budget_ticket,
                ctx=ctx,
            )
            await _log_request(
                ctx,
                cand.provider_name,
                model_name,
                key_label,
                "error",
                None,
                0.0,
                request_for_log,
                None,
                str(exc),
                upstream_model=cand.upstream_model,
            )
            raise UpstreamError(
                None,
                str(exc),
                delivery_state=ctx["delivery_state"],
            ) from exc

        latency = (time.time() - start) * 1000
        if resp.status_code >= 400:
            raw = await _bounded_error_bytes(resp)
            await resp.aclose()
            error_text = raw[:500].decode("utf-8", "replace")
            await _record_stats(
                model_name,
                cand.provider_name,
                "error",
                latency_ms=latency,
                key_label=key_label,
                client=client_name,
                budget_ticket=budget_ticket,
                ctx=ctx,
            )
            await _log_request(
                ctx,
                cand.provider_name,
                model_name,
                key_label,
                "error",
                resp.status_code,
                latency,
                request_for_log,
                None,
                error_text,
                upstream_model=cand.upstream_model,
            )
            raise UpstreamError(
                resp.status_code,
                error_text,
                body=raw,
                headers=_upstream_headers(resp),
                delivery_state=ctx["delivery_state"],
            )

        limit = int(ctx.get("max_response_bytes") or 0)

        async def outcome_unknown(code: str, message: str) -> None:
            """A 2xx transcription may already have run; never replay it."""
            await resp.aclose()
            ctx["delivery_state"] = "outcome_unknown"
            elapsed_ms = (time.time() - start) * 1000
            await _record_stats(
                model_name,
                cand.provider_name,
                "error",
                latency_ms=elapsed_ms,
                key_label=key_label,
                client=client_name,
                budget_ticket=budget_ticket,
                ctx=ctx,
            )
            await _log_request(
                ctx,
                cand.provider_name,
                model_name,
                key_label,
                "error",
                502,
                elapsed_ms,
                request_for_log,
                None,
                message,
                upstream_model=cand.upstream_model,
            )
            raise GatewayError(
                502,
                message,
                error_type="api_error",
                code=code,
            )

        declared_length = resp.headers.get("content-length")
        if limit > 0 and declared_length:
            try:
                declared = int(declared_length)
            except (TypeError, ValueError):
                declared = 0
            if declared > limit:
                await outcome_unknown(
                    "upstream_response_too_large",
                    f"upstream response exceeds client limit ({declared}/{limit} bytes)",
                )
        try:
            raw = await _read_limited_response(resp, limit)
        except UpstreamResponseTooLarge:
            await outcome_unknown(
                "upstream_response_too_large",
                f"upstream response exceeded the {limit}-byte client limit",
            )
        except httpx.HTTPError as exc:
            await outcome_unknown(
                "upstream_outcome_unknown",
                "upstream outcome unknown; automatic retry was suppressed",
            )
            raise AssertionError("unreachable") from exc

        await resp.aclose()
        try:
            data = json.loads(raw)
        except (TypeError, ValueError, UnicodeError):
            ctx["delivery_state"] = "outcome_unknown"
            msg = (
                f"upstream returned non-JSON response with status {resp.status_code}: "
                f"{raw[:200].decode('utf-8', 'replace')}"
            )
            elapsed_ms = (time.time() - start) * 1000
            await _record_stats(
                model_name,
                cand.provider_name,
                "error",
                latency_ms=elapsed_ms,
                key_label=key_label,
                client=client_name,
                budget_ticket=budget_ticket,
                ctx=ctx,
            )
            await _log_request(
                ctx,
                cand.provider_name,
                model_name,
                key_label,
                "error",
                502,
                elapsed_ms,
                request_for_log,
                None,
                msg,
                upstream_model=cand.upstream_model,
            )
            raise GatewayError(
                502,
                "upstream outcome unknown; automatic retry was suppressed",
                error_type="api_error",
                code="upstream_outcome_unknown",
            ) from None

        ctx["billing_units"] = _billing_units(
            ctx.get("endpoint", ""), request_for_log, data
        )
        await _record_stats(
            model_name,
            cand.provider_name,
            "ok",
            latency_ms=latency,
            key_label=key_label,
            client=client_name,
            budget_ticket=budget_ticket,
            ctx=ctx,
        )
        await _log_request(
            ctx,
            cand.provider_name,
            model_name,
            key_label,
            "ok",
            200,
            latency,
            request_for_log,
            data,
            None,
            upstream_model=cand.upstream_model,
        )
        headers_out = _upstream_headers(resp)
        headers_out["X-Request-ID"] = ctx["req_id"]
        headers_out["X-Polygate-Provider"] = _header_text(cand.provider_name)
        headers_out["X-Polygate-Upstream-Model"] = _header_text(cand.upstream_model)
        return JSONResponse(data, headers=headers_out)

    async def _forward_binary(
        cand: Candidate,
        payload: dict,
        model_name: str,
        url: str,
        ctx: dict,
        log_request=None,
    ) -> StreamingResponse:
        """Stream an opaque upstream response such as generated audio."""
        ctx["req_id"] = uuid.uuid4().hex
        ctx["route_pricing"] = dict(cand.route_pricing)
        ctx["delivery_state"] = "not_sent"
        await _bind_budget_attempt(ctx.get("budget_ticket"), ctx, cand.provider_name)
        started = time.time()
        headers = cand.provider.headers(cand.api_key)
        key_label = mask_key(cand.api_key)
        client_name = ctx.get("client", "")
        budget_ticket = ctx.get("budget_ticket")
        request_for_log = log_request if log_request is not None else payload
        ctx["billing_units"] = _billing_units(ctx.get("endpoint", ""), request_for_log)
        request = client.build_request(
            "POST",
            url,
            json=payload,
            headers=headers,
            timeout=_timeout_for(cand.provider),
        )
        try:
            resp = await client.send(request, stream=True)
            ctx["delivery_state"] = "response_started"
        except httpx.HTTPError as exc:
            ctx["delivery_state"] = _delivery_state_for_error(exc)
            await _record_stats(
                model_name,
                cand.provider_name,
                "error",
                key_label=key_label,
                client=client_name,
                budget_ticket=budget_ticket,
                ctx=ctx,
            )
            await _log_request(
                ctx,
                cand.provider_name,
                model_name,
                key_label,
                "error",
                None,
                0.0,
                request_for_log,
                None,
                str(exc),
                upstream_model=cand.upstream_model,
            )
            raise UpstreamError(
                None,
                str(exc),
                delivery_state=ctx["delivery_state"],
            ) from exc

        if resp.status_code >= 400:
            raw = await _bounded_error_bytes(resp)
            await resp.aclose()
            latency = (time.time() - started) * 1000
            await _record_stats(
                model_name,
                cand.provider_name,
                "error",
                latency_ms=latency,
                key_label=key_label,
                client=client_name,
                budget_ticket=budget_ticket,
                ctx=ctx,
            )
            await _log_request(
                ctx,
                cand.provider_name,
                model_name,
                key_label,
                "error",
                resp.status_code,
                latency,
                request_for_log,
                None,
                raw[:500].decode("utf-8", "replace"),
                upstream_model=cand.upstream_model,
            )
            raise UpstreamError(
                resp.status_code,
                raw[:500].decode("utf-8", "replace"),
                body=raw,
                headers=_upstream_headers(resp),
                delivery_state=ctx["delivery_state"],
            )

        media_type = resp.headers.get("content-type") or "application/octet-stream"
        limit = int(ctx.get("max_response_bytes") or 0)
        declared_length = resp.headers.get("content-length")
        if limit > 0 and declared_length:
            try:
                declared = int(declared_length)
            except (TypeError, ValueError):
                declared = 0
            if declared > limit:
                await resp.aclose()
                ctx["delivery_state"] = "outcome_unknown"
                msg = f"upstream binary response exceeds client limit ({declared}/{limit} bytes)"
                await _record_stats(
                    model_name,
                    cand.provider_name,
                    "error",
                    latency_ms=(time.time() - started) * 1000,
                    key_label=key_label,
                    client=client_name,
                    budget_ticket=budget_ticket,
                    ctx=ctx,
                )
                await _log_request(
                    ctx,
                    cand.provider_name,
                    model_name,
                    key_label,
                    "error",
                    502,
                    (time.time() - started) * 1000,
                    request_for_log,
                    None,
                    msg,
                    upstream_model=cand.upstream_model,
                )
                raise GatewayError(
                    502,
                    msg,
                    error_type="api_error",
                    code="upstream_response_too_large",
                )
        bytes_sent = 0
        stream_deadline = float(
            ctx.get("deadline_monotonic") or time.monotonic() + state.total_timeout
        )

        async def gen():
            nonlocal bytes_sent
            error: str | None = None
            try:
                response_iter = resp.aiter_bytes()
                while True:
                    remaining = stream_deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("total request deadline exceeded")
                    try:
                        chunk = await asyncio.wait_for(anext(response_iter), timeout=remaining)
                    except StopAsyncIteration:
                        break
                    bytes_sent += len(chunk)
                    if limit > 0 and bytes_sent > limit:
                        raise UpstreamResponseTooLarge(
                            f"upstream response exceeded the {limit}-byte client limit"
                        )
                    yield chunk
            except (asyncio.CancelledError, GeneratorExit):
                error = "client disconnected"
                raise
            except Exception as exc:
                error = str(exc)
                raise
            finally:
                await resp.aclose()
                latency = (time.time() - started) * 1000
                await _record_stats(
                    model_name,
                    cand.provider_name,
                    "error" if error else "ok",
                    latency_ms=latency,
                    key_label=key_label,
                    client=client_name,
                    budget_ticket=budget_ticket,
                    ctx=ctx,
                    billable=True,
                )
                await _log_request(
                    ctx,
                    cand.provider_name,
                    model_name,
                    key_label,
                    "error" if error else "ok",
                    None if error else 200,
                    latency,
                    request_for_log,
                    {"binary": True, "media_type": media_type, "bytes": bytes_sent},
                    error,
                    upstream_model=cand.upstream_model,
                )

        headers_out = _upstream_headers(resp)
        headers_out["X-Request-ID"] = ctx["req_id"]
        headers_out["X-Polygate-Provider"] = _header_text(cand.provider_name)
        headers_out["X-Polygate-Upstream-Model"] = _header_text(cand.upstream_model)
        for header in ("content-disposition", "content-length"):
            value = resp.headers.get(header)
            if value and "\n" not in value and "\r" not in value:
                headers_out[header] = value
        return StreamingResponse(gen(), media_type=media_type, headers=headers_out)

    async def _try_all(cands: list[Candidate], model_name: str, fn, snapshot=None):
        """依次尝试候选（Provider × Key），并在必要时故障切换。

        错误语义（对客户端友好）：
        * 上游 4xx（401/403/404/422 等，429 除外）属于「请求本身有问题」，
          换 Key / 换 Provider 都无济于事 —— 立刻中断并 **原样回传** 状态码与响应体。
        * 上游 429 属于 Key 维度问题：换下一个 Key；全部 Key 都 429 才回 429。
        * 连接错误 / 5xx 属于 Provider 维度问题：换下一个 Provider；全挂才回 502。
        """
        snapshot = snapshot or state.current
        deadline = time.monotonic() + snapshot.total_timeout
        last: UpstreamError | None = None
        last_client_error: UpstreamError | None = None
        attempted = False
        rate_limited = False
        circuit_open = False
        failed_providers: set[str] = set()
        retry_after_values: list[float] = []

        def _record_stream_terminal(outcome: str) -> None:
            """Settle breaker state only after the stream has really ended."""
            nonlocal circuit, key_breaker
            if outcome == "done":
                if circuit is not None:
                    circuit.record_success()
                if key_breaker is not None:
                    key_breaker.record_success()
            elif outcome in {
                "timeout",
                "upstream_error",
                "protocol_error",
                "incomplete",
            }:
                if circuit is not None:
                    _record_circuit_failure(circuit, provider_name)
                if key_breaker is not None:
                    key_breaker.record_failure()
            # client_disconnected is deliberately neutral: the provider did
            # not fail, and we do not have evidence of a completed response.

        for _attempt, cand in enumerate(cands[: snapshot.max_attempts]):
            provider_name = cand.provider_name
            if cand.provider_name in failed_providers:
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise GatewayError(
                    504, f"total request timeout for model '{model_name}'", error_type="service_unavailable"
                )
            circuit = snapshot.circuits.get(cand.provider_name)
            if circuit is not None and not circuit.allow():
                circuit_open = True
                continue
            # Key 级熔断：认证失效的 Key 短期内不再使用，避免每次请求白付一次 401 RTT
            key_breaker = snapshot.key_breakers.get(cand.provider_name, {}).get(cand.api_key)
            if key_breaker is not None and not key_breaker.allow():
                continue
            rl = snapshot.rate_limits.get(cand.provider_name)
            if rl:
                # 限流维度修正：按 Provider 计量（不是 provider:key），
                # 否则配 3 个 Key 会把有效限流放大 3 倍。
                rl_key = f"{cand.provider_name}"
                limiter = snapshot.limiter
                if isinstance(limiter, RateLimiter):
                    # 内存令牌桶是纯 CPU + 线程锁，直接调用；只有 Redis 这种阻塞 IO 才丢线程
                    ok = limiter.allow(rl_key, rl[0], rl[1])
                else:
                    ok = await asyncio.to_thread(limiter.allow, rl_key, rl[0], rl[1])
                if not ok:
                    rate_limited = True
                    continue
            attempted = True
            try:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise GatewayError(
                        504, f"total request timeout for model '{model_name}'", error_type="service_unavailable"
                    )
                result = await asyncio.wait_for(fn(cand), timeout=remaining)
                if isinstance(result, StreamingResponse) and getattr(
                    result, "_polygate_deferred_outcome", False
                ):
                    # HTTP headers are not completion proof for SSE.  A stream
                    # may still truncate, time out, or end without [DONE].
                    result._polygate_outcome_holder["callback"] = _record_stream_terminal
                    return result
                if circuit is not None:
                    circuit.record_success()
                if key_breaker is not None:
                    key_breaker.record_success()
                return result
            except TimeoutError as exc:
                last = UpstreamError(None, "total request deadline exceeded")
                raise GatewayError(504, last.message, error_type="service_unavailable") from exc
            except UpstreamError as exc:
                last = exc
                if is_rate_limited(exc.status):
                    # 429：Key 额度维度问题 → 先换下一个 Key 重试；
                    # 同时计入 Provider 熔断失败（配额耗尽的 Provider 不该继续被大量打）。
                    if key_breaker is not None:
                        key_breaker.record_failure()
                    if circuit is not None:
                        _record_circuit_failure(circuit, cand.provider_name)
                    delay = _retry_after_seconds(exc.headers.get("retry-after"))
                    if delay is not None:
                        retry_after_values.append(delay)
                    # Other keys may be healthy. Do not sleep behind one
                    # provider's Retry-After while an alternative can be tried.
                    continue
                if is_client_error(exc.status):
                    # 400/404/422：请求本身有问题 → 立刻中断，原样回传。
                    # 401/403 归入 Key 维度（见下），因为换 Key 可能有效。
                    last_client_error = exc
                    break
                if is_key_error(exc.status):
                    # 401/403：Key 维度问题 → 标记该 Key 并换下一个 Key
                    if key_breaker is not None:
                        key_breaker.record_failure()
                    if snapshot.retry_backoff and time.monotonic() + snapshot.retry_backoff < deadline:
                        await asyncio.sleep(snapshot.retry_backoff * random.uniform(0.5, 1.0))
                    continue
                if is_retryable(exc.status):
                    if exc.delivery_state == "outcome_unknown":
                        if circuit is not None:
                            _record_circuit_failure(circuit, cand.provider_name)
                        raise GatewayError(
                            502,
                            (
                                f"upstream outcome unknown for model '{model_name}'; "
                                "automatic retry was suppressed to avoid duplicate execution"
                            ),
                            error_type="api_error",
                            code="upstream_outcome_unknown",
                        ) from exc
                    # Connection/5xx failures are provider-wide. Skip the
                    # remaining keys of this provider and reach a fallback.
                    if circuit is not None:
                        _record_circuit_failure(circuit, cand.provider_name)
                    failed_providers.add(cand.provider_name)
                    continue
                # 兜底：不重试
                break

        if not attempted:
            if rate_limited and not circuit_open:
                raise GatewayError(
                    429,
                    f"rate limited for model '{model_name}'",
                    error_type="rate_limit_error",
                )
            if circuit_open:
                raise GatewayError(
                    503,
                    f"all providers circuit-open for model '{model_name}'",
                    error_type="service_unavailable",
                )

        # 客户端错误（4xx）优先原样回传：调用方需要知道是自己的问题，
        # 而不是被包装成 502 后触发无意义的 SDK 重试。
        if last_client_error is not None:
            raise GatewayError(
                last_client_error.status or 400,
                last_client_error.message,
                body=last_client_error.body,
                headers=last_client_error.headers,
                error_type=default_error_type(last_client_error.status),
            )

        # 上游持续 429：全部候选都被限流 → 明确回 429 并带上 Retry-After
        if last is not None and last.status == 429:
            headers = dict(last.headers or {})
            if retry_after_values:
                headers["retry-after"] = str(max(1, math.ceil(max(retry_after_values))))
            raise GatewayError(
                429,
                f"all keys rate-limited for model '{model_name}'",
                body=last.body,
                headers=headers,
                error_type="rate_limit_error",
            )

        if last is not None and is_key_error(last.status):
            raise GatewayError(
                last.status or 401,
                f"all keys rejected authentication for model '{model_name}'",
                body=last.body,
                headers=last.headers,
                error_type="authentication_error",
            )

        detail = f"all providers failed for model '{model_name}'"
        if last:
            detail += f": {last.message[:300]}"
        raise GatewayError(502, detail, error_type="api_error")

    def _ensure_model_kind(snapshot, model: str, allowed_kinds: set[str]) -> None:
        if model not in snapshot.models:
            return
        kind = snapshot.model_kinds.get(model, "chat")
        if kind not in allowed_kinds:
            expected = ", ".join(sorted(allowed_kinds))
            raise GatewayError(
                400,
                f"model '{model}' has kind '{kind}', which does not support this endpoint; expected kind: {expected}",
                error_type="invalid_request_error",
            )

    def _raise_no_candidates(
        snapshot,
        model: str,
        required: set[str] | None = None,
    ) -> None:
        """Distinguish an unknown model from a configured model with no route."""
        if model not in snapshot.models:
            raise HTTPException(status_code=404, detail=f"unknown model: {model}")
        requirements = required or set()
        if requirements:
            raise GatewayError(
                400,
                f"model '{model}' has no route supporting required capabilities: "
                + ", ".join(sorted(requirements)),
                error_type="invalid_request_error",
            )
        raise GatewayError(
            503,
            f"model '{model}' is configured but has no healthy route",
            headers={"Retry-After": "5"},
            error_type="service_unavailable",
            code="no_healthy_route",
        )

    async def _handle_chat(
        body: ChatRequest,
        client_name: str = "",
        snapshot=None,
        budget_ticket: dict | None = None,
        requirements: set[str] | None = None,
        request: Request | None = None,
        policy=None,
    ):
        snapshot = snapshot or state.current
        try:
            public_payload = body.model_dump(exclude_none=True)
            explicit = _normalize_requirements(public_payload.pop("polygate_requirements", []))
            required = _detected_requirements(public_payload, set(requirements or set()) | explicit)
            _ensure_model_kind(snapshot, body.model, {"chat"})
            cands = snapshot.router.candidates(body.model, required)
        except Exception:
            await _release_budget_ticket(budget_ticket)
            raise
        if not cands:
            await _release_budget_ticket(budget_ticket)
            _raise_no_candidates(snapshot, body.model, required)
        if body.stream and snapshot.stream_include_usage:
            public_payload.setdefault("stream_options", {"include_usage": True})
        ctx = _new_request_ctx(
            "/v1/chat/completions", client_name, budget_ticket, snapshot, policy=policy
        )
        ctx["request"] = request

        async def fn(cand: Candidate):
            # 每次用独立的副本，绝不 mutate 原始对外 payload（否则日志/重放会拿到上游模型名）
            upstream_payload = {**public_payload, "model": cand.upstream_model}
            if body.stream:
                return await _stream(cand, upstream_payload, body.model, ctx, log_request=public_payload)
            return await _forward_nonstream(
                cand, upstream_payload, body.model, cand.provider.chat_url, ctx, log_request=public_payload
            )

        try:
            result = await _try_all(cands, body.model, fn, snapshot)
            stats.record_request(
                body.model,
                "ok",
                policy.quota_key if policy is not None else client_name,
            )
            return result
        except (Exception, asyncio.CancelledError):
            stats.record_request(
                body.model,
                "error",
                policy.quota_key if policy is not None else client_name,
            )
            await _release_budget_ticket(budget_ticket)
            raise

    async def _handle_embeddings(
        body: EmbeddingsRequest,
        client_name: str = "",
        snapshot=None,
        budget_ticket: dict | None = None,
        requirements: set[str] | None = None,
        policy=None,
    ):
        snapshot = snapshot or state.current
        try:
            public_payload = body.model_dump(exclude_none=True)
            explicit = _normalize_requirements(public_payload.pop("polygate_requirements", []))
            required = _detected_requirements(public_payload, set(requirements or set()) | explicit)
            _ensure_model_kind(snapshot, body.model, {"embeddings"})
            cands = snapshot.router.candidates(body.model, required)
        except Exception:
            await _release_budget_ticket(budget_ticket)
            raise

        if not cands:
            await _release_budget_ticket(budget_ticket)
            _raise_no_candidates(snapshot, body.model, required)
        ctx = _new_request_ctx(
            "/v1/embeddings", client_name, budget_ticket, snapshot, policy=policy
        )

        async def fn(cand: Candidate):
            upstream_payload = {**public_payload, "model": cand.upstream_model}
            return await _forward_nonstream(
                cand,
                upstream_payload,
                body.model,
                cand.provider.embeddings_url,
                ctx,
                log_request=public_payload,
            )

        try:
            result = await _try_all(cands, body.model, fn, snapshot)
            stats.record_request(
                body.model,
                "ok",
                policy.quota_key if policy is not None else client_name,
            )
            return result
        except (Exception, asyncio.CancelledError):
            stats.record_request(
                body.model,
                "error",
                policy.quota_key if policy is not None else client_name,
            )
            await _release_budget_ticket(budget_ticket)
            raise

    async def _handle_json_protocol(
        body,
        *,
        endpoint: str,
        allowed_kinds: set[str],
        url_attr: str,
        client_name: str = "",
        snapshot=None,
        budget_ticket: dict | None = None,
        requirements: set[str] | None = None,
        stream_capable: bool = False,
        request: Request | None = None,
        policy=None,
    ):
        snapshot = snapshot or state.current
        model = str(getattr(body, "model", "") or "")
        try:
            public_payload = body.model_dump(exclude_none=True)
            explicit = _normalize_requirements(public_payload.pop("polygate_requirements", []))
            required = _detected_requirements(public_payload, set(requirements or set()) | explicit)
            _ensure_model_kind(snapshot, model, allowed_kinds)
            cands = snapshot.router.candidates(model, required)
        except Exception:
            await _release_budget_ticket(budget_ticket)
            raise
        if not cands:
            await _release_budget_ticket(budget_ticket)
            _raise_no_candidates(snapshot, model, required)

        ctx = _new_request_ctx(endpoint, client_name, budget_ticket, snapshot, policy=policy)
        ctx["request"] = request

        async def fn(cand: Candidate):
            upstream_payload = {**public_payload, "model": cand.upstream_model}
            url = str(getattr(cand.provider, url_attr))
            if stream_capable and bool(public_payload.get("stream")):
                return await _stream(
                    cand,
                    upstream_payload,
                    model,
                    ctx,
                    log_request=public_payload,
                    url=url,
                )
            return await _forward_nonstream(
                cand,
                upstream_payload,
                model,
                url,
                ctx,
                log_request=public_payload,
            )

        try:
            result = await _try_all(cands, model, fn, snapshot)
            stats.record_request(
                model,
                "ok",
                policy.quota_key if policy is not None else client_name,
            )
            return result
        except (Exception, asyncio.CancelledError):
            stats.record_request(
                model,
                "error",
                policy.quota_key if policy is not None else client_name,
            )
            await _release_budget_ticket(budget_ticket)
            raise

    async def _handle_binary_protocol(
        body,
        *,
        endpoint: str,
        allowed_kinds: set[str],
        url_attr: str,
        client_name: str = "",
        snapshot=None,
        budget_ticket: dict | None = None,
        policy=None,
    ):
        snapshot = snapshot or state.current
        model = str(getattr(body, "model", "") or "")
        try:
            public_payload = body.model_dump(exclude_none=True)
            _ensure_model_kind(snapshot, model, allowed_kinds)
            cands = snapshot.router.candidates(model)
        except Exception:
            await _release_budget_ticket(budget_ticket)
            raise
        if not cands:
            await _release_budget_ticket(budget_ticket)
            _raise_no_candidates(snapshot, model)
        ctx = _new_request_ctx(endpoint, client_name, budget_ticket, snapshot, policy=policy)

        async def fn(cand: Candidate):
            upstream_payload = {**public_payload, "model": cand.upstream_model}
            return await _forward_binary(
                cand,
                upstream_payload,
                model,
                str(getattr(cand.provider, url_attr)),
                ctx,
                log_request=public_payload,
            )

        try:
            result = await _try_all(cands, model, fn, snapshot)
            stats.record_request(
                model,
                "ok",
                policy.quota_key if policy is not None else client_name,
            )
            return result
        except (Exception, asyncio.CancelledError):
            stats.record_request(
                model,
                "error",
                policy.quota_key if policy is not None else client_name,
            )
            await _release_budget_ticket(budget_ticket)
            raise

    async def _handle_audio_multipart(
        request: Request,
        *,
        endpoint: str,
        allowed_kinds: set[str],
        url_attr: str,
    ):
        snapshot = state.current
        client_name, policy = _resolve_client(request, snapshot)
        form = await request.form()
        model = str(form.get("model") or "")
        upload = form.get("file")
        if not model or upload is None:
            raise HTTPException(status_code=400, detail="model and file are required")
        if not hasattr(upload, "read"):
            raise HTTPException(status_code=400, detail="file must be an uploaded file")

        content = await upload.read()
        filename = getattr(upload, "filename", None) or "audio.bin"
        content_type = getattr(upload, "content_type", None) or "application/octet-stream"
        extra = {key: value for key, value in form.items() if key not in {"model", "file"}}
        budget_ticket = await _enforce_client(
            client_name,
            policy,
            model,
            snapshot,
            {"model": model, **extra, "file_bytes": len(content)},
            completion_is_relevant=False,
            request=request,
        )
        try:
            requirements = _normalize_requirements(request.headers.get("x-polygate-require", ""))
            _ensure_model_kind(snapshot, model, allowed_kinds)
            cands = snapshot.router.candidates(model, requirements)
        except Exception:
            await _release_budget_ticket(budget_ticket)
            raise
        if not cands:
            await _release_budget_ticket(budget_ticket)
            _raise_no_candidates(snapshot, model, requirements)

        ctx = _new_request_ctx(endpoint, client_name, budget_ticket, snapshot, policy=policy)

        async def fn(cand: Candidate):
            return await _forward_transcription(
                cand,
                model,
                content,
                filename,
                content_type,
                extra,
                ctx,
                url=str(getattr(cand.provider, url_attr)),
            )

        try:
            result = await _try_all(cands, model, fn, snapshot)
            stats.record_request(
                model,
                "ok",
                policy.quota_key if policy is not None else client_name,
            )
            return result
        except (Exception, asyncio.CancelledError):
            stats.record_request(
                model,
                "error",
                policy.quota_key if policy is not None else client_name,
            )
            await _release_budget_ticket(budget_ticket)
            raise

    # ---------- 基础路由 ----------
    admin_headers = {
        "Cache-Control": "no-store",
        "Content-Security-Policy": (
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            "img-src 'self' data:; connect-src 'self'; base-uri 'none'; "
            "form-action 'self'; frame-ancestors 'none'"
        ),
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
    }
    login_failures: dict[str, list[float]] = {}

    def _admin_identity_payload(request: Request) -> dict[str, Any]:
        identity = _check_admin(request, "viewer")
        user = governance_store.get_user(identity.user_id) if identity.user_id else None
        return {
            "authenticated": True,
            "actor": identity.actor,
            "display_name": (user or {}).get("display_name", ""),
            "role": identity.role,
            "method": identity.method,
            "user_id": identity.user_id,
            "csrf_required": identity.method == "session",
            "permissions": {
                "view": identity.allows("viewer"),
                "operate": identity.allows("operator"),
                "manage": identity.allows("owner"),
            },
        }

    def _set_admin_cookies(response: Response, session, request: Request) -> None:
        secure = request.url.scheme == "https" or os.environ.get("POLYGATE_COOKIE_SECURE", "").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        response.set_cookie(
            _ADMIN_SESSION_COOKIE,
            session.token,
            max_age=max(1, int(session.expires_at - time.time())),
            httponly=True,
            secure=secure,
            samesite="strict",
            path="/",
        )
        response.set_cookie(
            _ADMIN_CSRF_COOKIE,
            session.csrf_token,
            max_age=max(1, int(session.expires_at - time.time())),
            httponly=False,
            secure=secure,
            samesite="strict",
            path="/",
        )

    @app.post("/v1/admin/login")
    async def admin_login(payload: AdminLoginRequest, request: Request, response: Response):
        ip = request.client.host if request.client else ""
        username = payload.username.strip()
        limiter_key = f"{ip}\0{username}"
        now = time.monotonic()
        failures = [stamp for stamp in login_failures.get(limiter_key, []) if now - stamp < 300]
        if len(failures) >= 5:
            login_failures[limiter_key] = failures
            governance_store.audit(
                AdminIdentity(username, "anonymous", "password"),
                "admin.login",
                outcome="rate_limited",
                ip=ip,
                user_agent=request.headers.get("user-agent", ""),
            )
            raise HTTPException(status_code=429, detail="too many login attempts; retry in 5 minutes")
        user = governance_store.authenticate(username, payload.password)
        if user is None:
            failures.append(now)
            login_failures[limiter_key] = failures
            governance_store.audit(
                AdminIdentity(username, "anonymous", "password"),
                "admin.login",
                outcome="denied",
                ip=ip,
                user_agent=request.headers.get("user-agent", ""),
            )
            raise HTTPException(status_code=401, detail="invalid username or password")
        login_failures.pop(limiter_key, None)
        session = governance_store.create_session(
            user,
            ip=ip,
            user_agent=request.headers.get("user-agent", ""),
        )
        _set_admin_cookies(response, session, request)
        governance_store.audit(
            session.identity,
            "admin.login",
            resource=user["id"],
            ip=ip,
            user_agent=request.headers.get("user-agent", ""),
            detail={"method": "password"},
        )
        return {
            "authenticated": True,
            "actor": user["username"],
            "display_name": user.get("display_name", ""),
            "role": user["role"],
            "expires_at": session.expires_at,
        }

    @app.post("/v1/admin/logout")
    async def admin_logout(request: Request, response: Response):
        identity = _check_admin(request, "viewer")
        token = request.cookies.get(_ADMIN_SESSION_COOKIE, "")
        governance_store.revoke_session(token)
        _audit(request, "admin.logout")
        response.delete_cookie(_ADMIN_SESSION_COOKIE, path="/", samesite="strict")
        response.delete_cookie(_ADMIN_CSRF_COOKIE, path="/", samesite="strict")
        return {"ok": True, "actor": identity.actor}

    @app.get("/v1/admin/me")
    async def admin_me(request: Request):
        return _admin_identity_payload(request)

    @app.get("/v1/admin/users")
    async def admin_users(request: Request):
        _check_admin(request, "owner")
        return governance_store.list_users()

    @app.post("/v1/admin/users", status_code=201)
    async def create_admin_user(payload: AdminUserCreate, request: Request):
        _check_admin(request, "owner")
        try:
            user = governance_store.create_user(
                payload.username,
                payload.password,
                role=payload.role,
                display_name=payload.display_name,
            )
        except ValueError as exc:
            _audit(request, "admin.user.create", outcome="error", detail={"error": str(exc)})
            raise HTTPException(status_code=409, detail=str(exc)) from None
        _audit(request, "admin.user.create", resource=user["id"], detail={"role": user["role"]})
        return user

    @app.patch("/v1/admin/users/{user_id}")
    async def update_admin_user(user_id: str, payload: AdminUserPatch, request: Request):
        _check_admin(request, "owner")
        patch = payload.model_dump(exclude_unset=True)
        before = governance_store.get_user(user_id)
        if before is None:
            raise HTTPException(status_code=404, detail="admin user not found")
        try:
            user = governance_store.update_user(user_id, patch)
        except KeyError:
            raise HTTPException(status_code=404, detail="admin user not found") from None
        except ValueError as exc:
            _audit(request, "admin.user.update", resource=user_id, outcome="error", detail={"error": str(exc)})
            raise HTTPException(status_code=409, detail=str(exc)) from None
        if "password" in patch or (patch.get("active") is False):
            governance_store.revoke_user_sessions(user_id)
        changed = sorted(name for name in patch if name != "password")
        if "password" in patch:
            changed.append("password")
        _audit(request, "admin.user.update", resource=user_id, detail={"changed": changed})
        return user

    @app.get("/v1/audit")
    async def audit_events(
        request: Request,
        limit: int = Query(50, ge=1, le=500),
        offset: int = Query(0, ge=0),
        actor: str | None = Query(None, max_length=80),
    ):
        _check_admin(request, "owner")
        rows = await asyncio.to_thread(governance_store.list_audit, limit, offset, actor)
        return {"items": rows, "limit": limit, "offset": offset, "next_offset": offset + len(rows)}

    @app.get("/", response_class=HTMLResponse)
    async def index():
        return HTMLResponse(ADMIN_HTML, headers=admin_headers)

    @app.get("/admin", response_class=HTMLResponse)
    async def admin():
        return HTMLResponse(ADMIN_HTML, headers=admin_headers)

    @app.get("/healthz")
    async def healthz():
        return {
            "status": "ok",
            "version": __version__,
            "providers": len(state.providers),
            "models": len(state.models),
        }

    @app.get("/readyz")
    async def readyz():
        """就绪检查：配置、Provider 和持久化写入链路都可用。"""
        ready = bool(state.providers) and any(p.api_keys for p in state.providers.values())
        if not ready:
            raise HTTPException(status_code=503, detail="not ready: no providers with api keys")
        if writer is not None:
            writer_health = writer.snapshot()
            if not writer_health.get("healthy", False):
                raise HTTPException(
                    status_code=503,
                    detail={
                        "message": "not ready: durable write pipeline is degraded",
                        "writer": writer_health,
                    },
                )
        return {"status": "ready", "providers": len(state.providers), "models": len(state.models)}

    @app.get("/metrics")
    async def metrics_route():
        gauges = [("polygate_up", {}, 1.0)]
        if writer is not None:
            snapshot = writer.snapshot()
            gauges.extend(
                (
                    ("polygate_sqlite_queue_size", {}, float(snapshot["queued"])),
                    ("polygate_sqlite_writes_total", {}, float(snapshot["written"])),
                    ("polygate_sqlite_dropped_writes_total", {}, float(snapshot["dropped"])),
                    ("polygate_sqlite_failed_writes_total", {}, float(snapshot["failed"])),
                    ("polygate_sqlite_flush_timeouts_total", {}, float(snapshot["flush_timeouts"])),
                    ("polygate_sqlite_healthy", {}, 1.0 if snapshot.get("healthy") else 0.0),
                )
            )
        if db_path:
            storage = sqlite_storage_snapshot(db_path)
            gauges.extend(
                (
                    ("polygate_sqlite_database_bytes", {}, float(storage["database_bytes"])),
                    ("polygate_sqlite_wal_bytes", {}, float(storage["wal_bytes"])),
                    ("polygate_sqlite_shm_bytes", {}, float(storage["shm_bytes"])),
                    ("polygate_sqlite_wal_to_database_ratio", {}, float(storage["wal_to_database_ratio"])),
                    ("polygate_sqlite_disk_free_bytes", {}, float(storage["disk_free_bytes"])),
                    ("polygate_sqlite_disk_used_ratio", {}, float(storage["disk_used_ratio"])),
                )
            )
        for name, c in state.circuits.items():
            s = 0 if c.state == "closed" else (1 if c.state == "open" else 2)
            gauges.append(("polygate_provider_circuit_state", {"provider": name}, s))
        limiter_health = (
            state.limiter.health_snapshot()
            if hasattr(state.limiter, "health_snapshot")
            else {"backend": "unknown", "available": True, "failures": 0}
        )
        gauges.extend(
            (
                (
                    "polygate_quota_backend_available",
                    {"backend": limiter_health.get("backend", "unknown")},
                    1.0 if limiter_health.get("available", True) else 0.0,
                ),
                (
                    "polygate_quota_backend_failures_total",
                    {"backend": limiter_health.get("backend", "unknown")},
                    float(limiter_health.get("failures", 0) or 0),
                ),
            )
        )
        return Response(
            content=metrics.render(extra_gauges=gauges),
            media_type="text/plain; version=0.0.4; charset=utf-8",
        )

    @app.get("/v1/compatibility")
    async def compatibility(
        request: Request,
        run_id: str | None = Query(None),
        limit: int = Query(1000, ge=1, le=5000),
    ):
        _check_admin(request)
        if compat_store is None:
            return {"run_id": None, "tested_at": None, "routes": []}
        rows = await asyncio.to_thread(compat_store.latest, run_id, limit)
        return _compat_view(rows)

    @app.post("/v1/compatibility/run")
    async def run_compatibility(payload: CompatibilityProbeRequest, request: Request):
        """主动运行最小成本探针；工具调用和 JSON 探针需要管理员显式选择。"""
        _check_admin(request, "operator")
        if compat_store is None:
            raise HTTPException(status_code=503, detail="compatibility store unavailable")
        probes: list[str] = []
        for probe in payload.probes or ["chat", "stream_usage"]:
            name = str(probe).strip().lower()
            if name not in _COMPAT_PROBES:
                raise HTTPException(status_code=400, detail=f"unknown compatibility probe: {name}")
            if name not in probes:
                probes.append(name)
        if not probes:
            raise HTTPException(status_code=400, detail="at least one probe is required")

        requested = {str(x).strip() for x in (payload.models or []) if str(x).strip()}
        snapshot = state.current
        routes: list[tuple[str, Candidate]] = []
        seen_routes: set[tuple[str, str, str]] = set()
        for public_model, model_routes in snapshot.models.items():
            if snapshot.model_kinds.get(public_model, "chat") != "chat":
                continue
            for route in model_routes:
                provider = snapshot.providers.get(route.provider)
                if provider is None or not provider.api_keys:
                    continue
                if requested and public_model not in requested and f"{route.provider}:{public_model}" not in requested:
                    continue
                route_key = (route.provider, public_model, route.model)
                if route_key in seen_routes:
                    continue
                seen_routes.add(route_key)
                routes.append(
                    (
                        public_model,
                        Candidate(route.provider, provider, provider.api_keys[0], route.model),
                    )
                )
        if not routes:
            raise HTTPException(status_code=404, detail="no matching chat routes for compatibility probe")
        if len(routes) * len(probes) > 200:
            raise HTTPException(status_code=400, detail="compatibility probe limit exceeded (200 calls)")

        run_id = uuid.uuid4().hex
        for public_model, cand in routes:
            for probe in probes:
                result = await _compat_call(cand, probe)
                compat_store.record(
                    run_id=run_id,
                    provider=cand.provider_name,
                    public_model=public_model,
                    upstream_model=cand.upstream_model,
                    probe=probe,
                    ok=result["ok"],
                    status_code=result["status_code"],
                    latency_ms=result["latency_ms"],
                    detail=result["detail"],
                )
                metrics.inc(
                    "polygate_compatibility_probe_total",
                    {"provider": cand.provider_name, "probe": probe, "status": "ok" if result["ok"] else "error"},
                )
        rows = await asyncio.to_thread(compat_store.latest, run_id, 5000)
        _audit(request, "compatibility.run", resource=run_id, detail={"probes": probes, "routes": len(routes)})
        return _compat_view(rows)

    @app.post("/v1/providers/{provider_name}/test")
    async def test_provider(
        provider_name: str,
        request: Request,
        payload: ProviderTestRequest | None = None,
    ):
        _check_admin(request, "operator")
        existing = state.providers.get(provider_name)
        base_url = str(
            payload.base_url if payload and payload.base_url else (existing.base_url if existing else "")
        ).rstrip("/")
        if not base_url:
            raise HTTPException(status_code=404, detail=f"provider not found: {provider_name}")
        api_key = payload.api_key if payload and payload.api_key else None
        if api_key is None and existing and existing.api_keys:
            api_key = existing.api_keys[0]
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        timeout = float(payload.timeout if payload else 8.0)
        started = time.perf_counter()
        status_code: int | None = None
        raw = bytearray()
        truncated = False
        try:
            async with client.stream(
                "GET",
                f"{base_url}/models",
                headers=headers,
                timeout=httpx.Timeout(timeout, connect=min(5.0, timeout)),
            ) as resp:
                status_code = resp.status_code
                async for chunk in resp.aiter_bytes():
                    remaining = 1024 * 1024 - len(raw)
                    if remaining <= 0:
                        truncated = True
                        break
                    raw.extend(chunk[:remaining])
        except httpx.HTTPError as exc:
            _audit(
                request,
                "provider.test",
                resource=provider_name,
                outcome="error",
                detail={"error": type(exc).__name__},
            )
            return {
                "provider": provider_name,
                "ok": False,
                "reachable": False,
                "status_code": None,
                "latency_ms": round((time.perf_counter() - started) * 1000, 1),
                "endpoint_present": False,
                "models": [],
                "error": str(exc)[:500],
            }

        endpoint_present = status_code not in (404, 405)
        reachable = status_code is not None and status_code < 500
        ok = bool(status_code and status_code < 400)
        discovered: list[str] = []
        error = ""
        if ok:
            try:
                body = json.loads(bytes(raw).decode("utf-8", "replace"))
                data = body.get("data") if isinstance(body, dict) else body
                if isinstance(data, list):
                    discovered = [
                        str(item.get("id")) for item in data[:500] if isinstance(item, dict) and item.get("id")
                    ]
            except Exception:
                error = "upstream did not return a JSON model list"
        elif raw:
            error = bytes(raw[:500]).decode("utf-8", "replace")
        result = {
            "provider": provider_name,
            "ok": ok,
            "reachable": reachable,
            "status_code": status_code,
            "latency_ms": round((time.perf_counter() - started) * 1000, 1),
            "endpoint_present": endpoint_present,
            "models": discovered,
            "error": error,
        }
        if truncated:
            result["truncated"] = True
        metrics.inc(
            "polygate_provider_test_total",
            {"provider": provider_name, "status": "ok" if ok else "error"},
        )
        _audit(
            request,
            "provider.test",
            resource=provider_name,
            outcome="ok" if ok else "error",
            detail={"status_code": status_code, "reachable": reachable},
        )
        return result

    @app.get("/v1/models")
    async def list_models(request: Request, kind: str | None = Query(None, max_length=40)):
        snapshot = state.current
        _resolve_client(request, snapshot)
        selected_kind = (kind or "chat").strip().lower()
        data = [
            {
                "id": name,
                "object": "model",
                "owned_by": routes[0].provider,
                "polygate_kind": snapshot.model_kinds.get(name, "chat"),
            }
            for name, routes in snapshot.models.items()
            if selected_kind == "all" or snapshot.model_kinds.get(name, "chat") == selected_kind
        ]
        return {"object": "list", "data": data}

    # ---------- 虚拟 Key 生命周期 ----------
    @app.get("/v1/client-keys")
    async def list_client_keys(request: Request):
        _check_admin(request)
        return [record.public() for record in client_key_store.list(include_revoked=True)]

    @app.post("/v1/client-keys")
    async def create_client_key(payload: ClientKeyCreate, request: Request):
        _check_admin(request, "owner")
        try:
            record, secret = client_key_store.create(
                name=payload.name,
                models=payload.models,
                rpm=payload.rpm,
                rpm_burst=payload.rpm_burst,
                tpm=payload.tpm,
                max_concurrency=payload.max_concurrency,
                max_response_bytes=payload.max_response_bytes,
                daily_calls=payload.daily_calls,
                monthly_calls=payload.monthly_calls,
                monthly_budget=payload.monthly_budget,
                expires_at=payload.expires_at,
                note=payload.note,
                workspace=payload.workspace,
                department=payload.department,
            )
        except ValueError as exc:
            _audit(request, "client_key.create", outcome="error", detail={"error": str(exc)})
            raise HTTPException(status_code=409, detail=str(exc)) from None
        try:
            _reload_runtime(_runtime_config(config_store.load()))
        except Exception:
            client_key_store.revoke(record.id)
            _audit(request, "client_key.create", resource=record.id, outcome="error")
            raise HTTPException(status_code=500, detail="failed to publish client key") from None
        _audit(
            request,
            "client_key.create",
            resource=record.id,
            detail={"workspace": record.workspace, "department": record.department},
        )
        return {"key": secret, "client_key": record.public()}

    @app.patch("/v1/client-keys/{key_id}")
    async def update_client_key(key_id: str, payload: ClientKeyPatch, request: Request):
        _check_admin(request, "owner")
        try:
            record = client_key_store.update(key_id, payload.model_dump(exclude_unset=True))
        except KeyError:
            raise HTTPException(status_code=404, detail="client key not found") from None
        except ValueError as exc:
            _audit(request, "client_key.update", resource=key_id, outcome="error", detail={"error": str(exc)})
            raise HTTPException(status_code=409, detail=str(exc)) from None
        _reload_runtime(_runtime_config(config_store.load()))
        _audit(request, "client_key.update", resource=key_id, detail={"changed": sorted(payload.model_fields_set)})
        return record.public()

    @app.post("/v1/client-keys/{key_id}/rotate")
    async def rotate_client_key(key_id: str, request: Request):
        _check_admin(request, "owner")
        try:
            record, secret = client_key_store.rotate(key_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="client key not found") from None
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None
        _reload_runtime(_runtime_config(config_store.load()))
        _audit(request, "client_key.rotate", resource=key_id)
        return {"key": secret, "client_key": record.public()}

    @app.delete("/v1/client-keys/{key_id}")
    async def revoke_client_key(key_id: str, request: Request):
        _check_admin(request, "owner")
        try:
            record = client_key_store.revoke(key_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="client key not found") from None
        _reload_runtime(_runtime_config(config_store.load()))
        _audit(request, "client_key.revoke", resource=key_id)
        return record.public()

    # ---------- 配置读写（存 SQLite，绝不写回 yaml；热重载） ----------
    @app.get("/v1/config")
    async def get_config(request: Request):
        _check_admin(request)
        revision = config_store.revision()
        view = state.editable()
        view["config_path"] = config_path or "(内存配置)"
        view["storage"] = "sqlite" if db_path else "memory"
        view["yaml_writable"] = False
        view["revision"] = revision
        return JSONResponse(
            view,
            headers={"ETag": f'"{revision}"', "Cache-Control": "no-store"},
        )

    @app.post("/v1/config/validate")
    async def validate_config(payload: ConfigPatch, request: Request):
        _check_admin(request)
        current_revision = config_store.revision()
        if payload.revision and payload.revision != current_revision:
            raise HTTPException(status_code=409, detail="configuration changed; reload before saving")
        overrides, changed = _merge_config_patch(config_store.load(), payload)
        try:
            _, candidate = _validate_effective_config(overrides)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"invalid configuration: {exc}") from None
        return {
            "ok": True,
            "revision": current_revision,
            "changed": changed,
            "diff": _config_diff(state.editable(), candidate),
        }

    @app.put("/v1/config")
    async def put_config(payload: ConfigPatch, request: Request):
        identity = _check_admin(request, "owner")
        current_overrides = config_store.load()
        current_revision = config_store.revision()
        current_view = state.editable()
        if payload.revision and payload.revision != current_revision:
            raise HTTPException(status_code=409, detail="configuration changed; reload before saving")
        overrides, changed = _merge_config_patch(current_overrides, payload)
        try:
            candidate_cfg, candidate_view = _validate_effective_config(overrides)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"invalid configuration: {exc}") from None
        diff = _config_diff(current_view, candidate_view)
        persisted_overrides, created_refs = secret_store.stage_overrides(overrides)
        if payload.revision:
            saved = config_store.save_if_revision(persisted_overrides, payload.revision)
        else:
            config_store.save(persisted_overrides)
            saved = True
        if not saved:
            secret_store.delete(created_refs)
            raise HTTPException(status_code=409, detail="configuration changed; reload before saving")
        try:
            published_cfg = secret_store.resolve_merged_config(
                merge_config(base_cfg, persisted_overrides), persisted_overrides
            )
            _reload_runtime(published_cfg)
        except Exception:
            config_store.save(current_overrides)
            secret_store.delete(created_refs)
            raise HTTPException(
                status_code=500, detail="configuration publish failed; previous snapshot retained"
            ) from None
        _prune_provider_secrets()
        revision = config_store.revision()
        _record_config_version("update", identity.actor, "通过管理台更新配置")
        _audit(
            request,
            "config.update",
            resource=revision,
            before_hash=current_revision,
            after_hash=revision,
            detail={"changed": changed},
        )
        return {
            "ok": True,
            "changed": changed,
            "providers": list(state.providers.keys()),
            "budget": dict(state.budget),
            "routing": {"capability_mode": state.capability_mode},
            "revision": revision,
            "diff": diff,
        }

    @app.delete("/v1/config")
    async def reset_config(request: Request):
        """清除所有 SQLite 覆盖，回到 config.yaml 的原始配置。"""
        identity = _check_admin(request, "owner")
        previous_revision = config_store.revision()
        try:
            _reload_runtime(_runtime_config({}))
        except Exception:
            raise HTTPException(status_code=500, detail="failed to build base configuration") from None
        config_store.save({})
        _prune_provider_secrets()
        revision = config_store.revision()
        _record_config_version("reset", identity.actor, "清除数据库覆盖，回到配置文件")
        _audit(
            request,
            "config.reset",
            resource=revision,
            before_hash=previous_revision,
            after_hash=revision,
        )
        return {
            "ok": True,
            "providers": list(state.providers.keys()),
            "revision": revision,
        }

    @app.post("/v1/config/reload")
    async def reload_config(request: Request):
        nonlocal base_cfg
        identity = _check_admin(request, "owner")
        new_cfg = load_config(config_path) if config_path else base_cfg
        overrides = config_store.load()
        original = copy.deepcopy(overrides)
        _import_legacy_client_keys(overrides, new_cfg)
        overrides, created_refs = secret_store.stage_overrides(overrides)
        published_cfg = secret_store.resolve_merged_config(merge_config(new_cfg, overrides), overrides)
        try:
            _reload_runtime(published_cfg)
        except Exception:
            secret_store.delete(created_refs)
            raise HTTPException(status_code=400, detail="invalid configuration: runtime build failed") from None
        base_cfg = new_cfg
        if overrides != original:
            config_store.save(overrides)
        _prune_provider_secrets()
        revision = config_store.revision()
        _record_config_version("reload", identity.actor, "从配置文件重新加载")
        _audit(request, "config.reload", resource=revision)
        return {
            "ok": True,
            "providers": list(state.providers.keys()),
            "revision": revision,
        }

    @app.get("/v1/config/history")
    async def config_history(request: Request, limit: int = Query(50, ge=1, le=200)):
        _check_admin(request)
        return await asyncio.to_thread(config_store.history, limit)

    @app.get("/v1/config/history/{version_id}")
    async def config_history_version(version_id: int, request: Request):
        _check_admin(request)
        version = await asyncio.to_thread(config_store.get_version, version_id)
        if version is None:
            raise HTTPException(status_code=404, detail="configuration version not found")
        return version

    @app.post("/v1/config/rollback")
    async def rollback_config(payload: ConfigRollbackRequest, request: Request):
        identity = _check_admin(request, "owner")
        current_overrides = config_store.load()
        current_revision = config_store.revision()
        current_view = state.editable()
        expected_revision = payload.revision or current_revision
        if expected_revision != current_revision:
            raise HTTPException(status_code=409, detail="configuration changed; reload before rolling back")
        version = await asyncio.to_thread(config_store.get_version, payload.version_id)
        if version is None:
            raise HTTPException(status_code=404, detail="configuration version not found")
        candidate_overrides = copy.deepcopy(version.get("data") or {})
        try:
            _, candidate_view = _validate_effective_config(candidate_overrides)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"invalid configuration version: {exc}") from None
        persisted_overrides, created_refs = secret_store.stage_overrides(candidate_overrides)
        if not config_store.save_if_revision(persisted_overrides, current_revision):
            secret_store.delete(created_refs)
            raise HTTPException(status_code=409, detail="configuration changed; reload before rolling back")
        try:
            published_cfg = secret_store.resolve_merged_config(
                merge_config(base_cfg, persisted_overrides), persisted_overrides
            )
            _reload_runtime(published_cfg)
        except Exception:
            config_store.save(current_overrides)
            secret_store.delete(created_refs)
            raise HTTPException(
                status_code=500,
                detail="configuration rollback failed; current snapshot retained",
            ) from None
        _prune_provider_secrets()
        revision = config_store.revision()
        _record_config_version("rollback", identity.actor, f"回滚到版本 {payload.version_id}")
        _audit(
            request,
            "config.rollback",
            resource=revision,
            before_hash=current_revision,
            after_hash=revision,
            detail={"version_id": payload.version_id},
        )
        return {
            "ok": True,
            "version_id": payload.version_id,
            "revision": revision,
            "diff": _config_diff(current_view, candidate_view),
        }

    # ---------- 状态与统计 ----------
    @app.get("/v1/status")
    async def status(request: Request):
        _check_admin(request)
        prov_status = {}
        for name, c in state.circuits.items():
            prov_status[name] = {
                **c.snapshot(),
                "keys": len(state.providers[name].api_keys),
                "rate_limit": state.rate_limits.get(name),
            }
        clients = {}
        for pol in state.client_keys.values():
            name = pol.name or pol.key_prefix or "client"
            quota_key = pol.quota_key or name
            u = (
                await asyncio.to_thread(quota.usage, pol, quota_key)
                if quota is not None
                else {}
            )
            record = client_key_store.get(pol.id)
            clients[quota_key] = {
                "id": pol.id,
                "name": name,
                "key_prefix": pol.key_prefix,
                "workspace": record.workspace if record else "default",
                "department": record.department if record else "",
                "models": sorted(pol.models),
                "rpm": pol.rpm,
                "tpm": pol.tpm,
                "max_concurrency": pol.max_concurrency,
                "active_concurrency": (
                    quota.active_concurrency(quota_key) if quota is not None else 0
                ),
                "max_response_bytes": pol.max_response_bytes,
                "daily_calls": pol.daily_calls,
                "monthly_calls": pol.monthly_calls,
                "monthly_budget": pol.monthly_budget,
                "expires_at": pol.expires_at,
                "usage": u,
            }
        alerting = (
            state.alerter.snapshot()
            if state.alerter is not None
            else {"enabled": False, "muted_events": 0, "cooldown_sec": 0}
        )
        quota_persistent = bool(db_path)
        quota_backend = (
            state.limiter.health_snapshot()
            if hasattr(state.limiter, "health_snapshot")
            else {
                "backend": "unknown",
                "available": True,
                "degraded_since": None,
                "degraded_seconds": 0.0,
                "failures": 0,
                "last_error": "",
            }
        )
        billing_period = (
            quota.billing_period()
            if quota is not None
            else {"timezone": state.billing_timezone}
        )
        storage_health = sqlite_storage_snapshot(db_path) if db_path else None
        if storage_health is not None and writer is not None:
            storage_health["writer"] = writer.snapshot()
        return {
            "version": __version__,
            "demo": {
                "enabled": demo_enabled,
                "title": "十分钟看懂 polygate" if demo_enabled else "",
            },
            "providers": prov_status,
            "models": [
                {
                    "id": name,
                    "kind": state.model_kinds.get(name, "chat"),
                    "routes": [
                        {
                            "provider": r.provider,
                            "model": r.model,
                            "weight": r.weight,
                            "capabilities": sorted(r.capabilities),
                            "pricing": dict(r.pricing),
                        }
                        for r in routes
                    ],
                }
                for name, routes in state.models.items()
            ],
            "clients": clients,
            "alerting": alerting,
            "quota_persistent": quota_persistent,
            "quota_note": "" if quota_persistent else "未配置 db_path，仅 RPM/白名单生效",
            "quota_backend": quota_backend,
            "billing_period": billing_period,
            "schema_upgrade": schema_upgrade,
            "retention": dict(retention_status),
            "storage_health": storage_health,
        }

    @app.get("/v1/demo/status")
    async def demo_info(request: Request):
        _check_admin(request)
        if not demo_enabled:
            return {
                "enabled": False,
                "command": "python run.py --demo",
                "title": "用独立演示环境体验项目能力",
                "subtitle": "演示模式使用本地 Mock Provider 和临时数据库，不接触真实密钥。",
            }
        return demo_status()

    @app.post("/v1/demo/reset")
    async def demo_reset(request: Request):
        _check_admin(request, "operator")
        if not demo_enabled:
            raise HTTPException(status_code=404, detail="demo mode is not enabled")
        if writer is None:
            raise HTTPException(status_code=503, detail="demo database is unavailable")
        for table in ("requests", "costs", "calls", "budget_leases", "budget_periods"):
            writer.execute(f"DELETE FROM {table}")
        stats.reset()
        config_store.save({})
        _reload_runtime(_runtime_config({}))
        seeded = seed_demo_history(store, reqlog, cost)
        _audit(request, "demo.reset", detail={"seeded_calls": seeded})
        return {"ok": True, "seeded_calls": seeded, "revision": config_store.revision()}

    @app.get("/v1/usage")
    async def usage(request: Request):
        _check_admin(request)
        snap = stats.snapshot()
        snap["scope"] = "process"
        if store is not None:
            # DB 读取放到线程里，避免大表 COUNT 阻塞事件循环
            snap["persisted_total_calls"] = await asyncio.to_thread(store.total_calls)
        else:
            snap["persisted_total_calls"] = 0
        return snap

    @app.get("/v1/usage/history")
    async def usage_history(request: Request, days: int = Query(7, ge=1, le=90)):
        _check_admin(request)
        if store is None:
            return []
        return await asyncio.to_thread(store.daily_summary, days)

    @app.get("/v1/costs")
    async def costs(request: Request):
        _check_admin(request)
        if cost is None:
            raise HTTPException(status_code=503, detail="cost tracking disabled (no db_path)")
        return await asyncio.to_thread(cost.summary)

    @app.get("/v1/billing/reconcile")
    async def billing_reconcile(
        request: Request,
        days: int = Query(30, ge=1, le=3650),
    ):
        _check_admin(request)
        if cost is None:
            raise HTTPException(status_code=503, detail="cost tracking disabled (no db_path)")
        since = time.time() - days * 86400
        return await asyncio.to_thread(cost.reconcile, since)

    @app.get("/v1/requests")
    async def list_requests(
        request: Request,
        limit: int = Query(50, ge=1, le=500),
        offset: int = Query(0, ge=0),
        model: str = Query(None),
        status: str = Query(None),
        client: str = Query(None),
    ):
        _check_admin(request)
        if reqlog is None:
            return []
        return await asyncio.to_thread(reqlog.list, limit, offset, model, status, client)

    @app.get("/v1/requests/groups")
    async def list_request_groups(
        request: Request,
        limit: int = Query(50, ge=1, le=200),
        offset: int = Query(0, ge=0),
        model: str = Query(None),
        status: str = Query(None),
        client: str = Query(None),
    ):
        identity = _check_admin(request)
        if reqlog is None:
            return []
        groups = await asyncio.to_thread(
            reqlog.groups, limit, offset, model, status, client
        )
        if _may_view_request_bodies(identity):
            return groups
        return [_redact_request_bodies(item) for item in groups]

    @app.get("/v1/requests/groups/{group_id}")
    async def get_request_group(group_id: str, request: Request):
        identity = _check_admin(request)
        if reqlog is None:
            raise HTTPException(status_code=503, detail="request logging disabled")
        entry = await asyncio.to_thread(reqlog.group, group_id)
        if not entry:
            raise HTTPException(status_code=404, detail=f"request group not found: {group_id}")
        return entry if _may_view_request_bodies(identity) else _redact_request_bodies(entry)

    @app.get("/v1/requests/{req_id}")
    async def get_request(req_id: str, request: Request):
        identity = _check_admin(request)
        if reqlog is None:
            raise HTTPException(status_code=503, detail="request logging disabled")
        entry = await asyncio.to_thread(reqlog.get, req_id)
        if not entry:
            raise HTTPException(status_code=404, detail=f"request not found: {req_id}")
        return entry if _may_view_request_bodies(identity) else _redact_request_bodies(entry)

    @app.post("/v1/requests/{req_id}/replay")
    async def replay(req_id: str, request: Request):
        identity = _check_admin(request, "operator")
        if not _may_view_request_bodies(identity):
            raise HTTPException(status_code=403, detail="request body viewing is restricted")
        if reqlog is None:
            raise HTTPException(status_code=503, detail="request logging disabled")
        entry = await asyncio.to_thread(reqlog.get, req_id)
        if not entry or not entry.get("request"):
            raise HTTPException(status_code=404, detail=f"request not found: {req_id}")
        endpoint = entry["endpoint"]
        req = entry["request"]
        if endpoint == "/v1/chat/completions":
            result = await _handle_chat(ChatRequest(**req))
            _audit(request, "request.replay", resource=req_id, detail={"endpoint": endpoint})
            return result
        if endpoint == "/v1/embeddings":
            result = await _handle_embeddings(EmbeddingsRequest(**req))
            _audit(request, "request.replay", resource=req_id, detail={"endpoint": endpoint})
            return result
        if endpoint == "/v1/responses":
            result = await _handle_json_protocol(
                ResponsesRequest(**req),
                endpoint=endpoint,
                allowed_kinds={"responses"},
                url_attr="responses_url",
                stream_capable=True,
            )
            _audit(request, "request.replay", resource=req_id, detail={"endpoint": endpoint})
            return result
        if endpoint == "/v1/images/generations":
            result = await _handle_json_protocol(
                ImagesGenerationRequest(**req),
                endpoint=endpoint,
                allowed_kinds={"images"},
                url_attr="images_url",
            )
            _audit(request, "request.replay", resource=req_id, detail={"endpoint": endpoint})
            return result
        if endpoint == "/v1/rerank":
            result = await _handle_json_protocol(
                RerankRequest(**req),
                endpoint=endpoint,
                allowed_kinds={"rerank"},
                url_attr="rerank_url",
            )
            _audit(request, "request.replay", resource=req_id, detail={"endpoint": endpoint})
            return result
        if endpoint == "/v1/audio/speech":
            result = await _handle_binary_protocol(
                SpeechRequest(**req),
                endpoint=endpoint,
                allowed_kinds={"speech", "audio"},
                url_attr="speech_url",
            )
            _audit(request, "request.replay", resource=req_id, detail={"endpoint": endpoint})
            return result
        raise HTTPException(status_code=400, detail=f"cannot replay endpoint: {endpoint}")

    @app.post("/v1/replay-lab")
    async def replay_lab(payload: ReplayLabRequest, request: Request):
        """把同一条历史请求依次重放到多个公开模型，并生成对比结果。"""
        identity = _check_admin(request, "operator")
        if not _may_view_request_bodies(identity):
            raise HTTPException(status_code=403, detail="request body viewing is restricted")
        if reqlog is None:
            raise HTTPException(status_code=503, detail="request logging disabled")
        entry = await asyncio.to_thread(reqlog.get, payload.request_id)
        if not entry or not entry.get("request"):
            raise HTTPException(status_code=404, detail=f"request not found: {payload.request_id}")

        endpoint = entry["endpoint"]
        if endpoint not in ("/v1/chat/completions", "/v1/embeddings"):
            raise HTTPException(status_code=400, detail=f"cannot replay endpoint: {endpoint}")
        base_request = copy.deepcopy(entry["request"])
        original_model = str(base_request.get("model") or "")
        targets: list[str] = []
        for name in payload.models or [original_model]:
            name = str(name).strip()
            if name and name not in targets:
                targets.append(name)
        if not targets:
            raise HTTPException(status_code=400, detail="no replay target models")

        target_snapshot = state.current
        expected_kind = "embeddings" if endpoint == "/v1/embeddings" else "chat"
        results: list[dict] = []
        for target_model in targets:
            if target_model not in target_snapshot.models:
                results.append(
                    {
                        "model": target_model,
                        "ok": False,
                        "status_code": 404,
                        "latency_ms": 0,
                        "error": f"unknown model: {target_model}",
                    }
                )
                continue
            actual_kind = target_snapshot.model_kinds.get(target_model, "chat")
            if actual_kind != expected_kind:
                results.append(
                    {
                        "model": target_model,
                        "ok": False,
                        "status_code": 400,
                        "latency_ms": 0,
                        "error": f"model kind is '{actual_kind}', expected '{expected_kind}'",
                    }
                )
                continue
            replay_request = copy.deepcopy(base_request)
            replay_request["model"] = target_model
            # 对比必须拿到完整 JSON；原始请求即使开启 stream，也只在这里关闭。
            replay_request["stream"] = False
            replay_request.pop("stream_options", None)
            started = time.perf_counter()
            try:
                if endpoint == "/v1/chat/completions":
                    response = await _handle_chat(
                        ChatRequest(**replay_request),
                        client_name="replay-lab",
                        snapshot=target_snapshot,
                    )
                else:
                    response = await _handle_embeddings(
                        EmbeddingsRequest(**replay_request),
                        client_name="replay-lab",
                        snapshot=target_snapshot,
                    )
                latency_ms = (time.perf_counter() - started) * 1000
                data, prompt, completion = _response_payload(response, payload.include_response)
                usage_available = prompt > 0 or completion > 0
                results.append(
                    {
                        "model": target_model,
                        "ok": True,
                        "status_code": int(getattr(response, "status_code", 200)),
                        "provider": response.headers.get("x-polygate-provider", ""),
                        "upstream_model": response.headers.get("x-polygate-upstream-model", ""),
                        "latency_ms": round(latency_ms, 3),
                        "cost": (
                            round(compute_cost(prompt, completion, target_snapshot.pricing, target_model), 8)
                            if usage_available
                            else None
                        ),
                        "usage": {"prompt_tokens": prompt, "completion_tokens": completion},
                        "usage_available": usage_available,
                        "response": data,
                    }
                )
            except GatewayError as exc:
                results.append(
                    {
                        "model": target_model,
                        "ok": False,
                        "status_code": exc.status_code,
                        "latency_ms": round((time.perf_counter() - started) * 1000, 3),
                        "error": exc.message,
                    }
                )
            except HTTPException as exc:
                results.append(
                    {
                        "model": target_model,
                        "ok": False,
                        "status_code": int(exc.status_code),
                        "latency_ms": round((time.perf_counter() - started) * 1000, 3),
                        "error": str(exc.detail),
                    }
                )
            except Exception as exc:
                results.append(
                    {
                        "model": target_model,
                        "ok": False,
                        "status_code": 500,
                        "latency_ms": round((time.perf_counter() - started) * 1000, 3),
                        "error": str(exc)[:500],
                    }
                )

        successful = [r for r in results if r.get("ok")]
        fastest = min(successful, key=lambda r: r["latency_ms"])["model"] if successful else None
        priced = [r for r in successful if r.get("cost") is not None]
        cheapest = min(priced, key=lambda r: r["cost"])["model"] if priced else None
        _audit(
            request,
            "request.replay_lab",
            resource=payload.request_id,
            detail={"targets": targets, "successful": len(successful)},
        )
        return {
            "source_request_id": payload.request_id,
            "source_model": original_model,
            "endpoint": endpoint,
            "results": results,
            "summary": {
                "all_ok": len(successful) == len(results),
                "successful": len(successful),
                "failed": len(results) - len(successful),
                "fastest_model": fastest,
                "lowest_cost_model": cheapest,
            },
        }

    # ---------- 推理接口 ----------
    @app.post("/v1/chat/completions")
    async def chat_completions(body: ChatRequest, request: Request):
        snapshot = state.current
        client_name, policy = _resolve_client(request, snapshot)
        requirements = _normalize_requirements(request.headers.get("x-polygate-require", ""))
        budget_ticket = await _enforce_client(
            client_name,
            policy,
            body.model,
            snapshot,
            body.model_dump(exclude_none=True),
            request=request,
        )
        return await _handle_chat(
            body,
            client_name,
            snapshot,
            budget_ticket,
            requirements,
            request=request,
            policy=policy,
        )

    @app.post("/v1/embeddings")
    async def embeddings(body: EmbeddingsRequest, request: Request):
        snapshot = state.current
        client_name, policy = _resolve_client(request, snapshot)
        requirements = _normalize_requirements(request.headers.get("x-polygate-require", ""))
        budget_ticket = await _enforce_client(
            client_name,
            policy,
            body.model,
            snapshot,
            body.model_dump(exclude_none=True),
            completion_is_relevant=False,
            request=request,
        )
        return await _handle_embeddings(
            body,
            client_name,
            snapshot,
            budget_ticket,
            requirements,
            policy=policy,
        )

    @app.post("/v1/responses")
    async def responses(body: ResponsesRequest, request: Request):
        snapshot = state.current
        client_name, policy = _resolve_client(request, snapshot)
        requirements = _normalize_requirements(request.headers.get("x-polygate-require", ""))
        payload = body.model_dump(exclude_none=True)
        budget_ticket = await _enforce_client(
            client_name,
            policy,
            body.model,
            snapshot,
            payload,
            request=request,
        )
        return await _handle_json_protocol(
            body,
            endpoint="/v1/responses",
            allowed_kinds={"responses"},
            url_attr="responses_url",
            client_name=client_name,
            snapshot=snapshot,
            budget_ticket=budget_ticket,
            requirements=requirements,
            stream_capable=True,
            request=request,
            policy=policy,
        )

    @app.post("/v1/images/generations")
    async def image_generations(body: ImagesGenerationRequest, request: Request):
        snapshot = state.current
        client_name, policy = _resolve_client(request, snapshot)
        requirements = _normalize_requirements(request.headers.get("x-polygate-require", ""))
        budget_ticket = await _enforce_client(
            client_name,
            policy,
            body.model,
            snapshot,
            body.model_dump(exclude_none=True),
            completion_is_relevant=False,
            request=request,
        )
        return await _handle_json_protocol(
            body,
            endpoint="/v1/images/generations",
            allowed_kinds={"images"},
            url_attr="images_url",
            client_name=client_name,
            snapshot=snapshot,
            budget_ticket=budget_ticket,
            requirements=requirements,
            request=request,
            policy=policy,
        )

    @app.post("/v1/rerank")
    async def rerank(body: RerankRequest, request: Request):
        snapshot = state.current
        client_name, policy = _resolve_client(request, snapshot)
        requirements = _normalize_requirements(request.headers.get("x-polygate-require", ""))
        budget_ticket = await _enforce_client(
            client_name,
            policy,
            body.model,
            snapshot,
            body.model_dump(exclude_none=True),
            completion_is_relevant=False,
            request=request,
        )
        return await _handle_json_protocol(
            body,
            endpoint="/v1/rerank",
            allowed_kinds={"rerank"},
            url_attr="rerank_url",
            client_name=client_name,
            snapshot=snapshot,
            budget_ticket=budget_ticket,
            requirements=requirements,
            request=request,
            policy=policy,
        )

    @app.post("/v1/completions")
    async def completions(body: dict, request: Request):
        snapshot = state.current
        client_name, policy = _resolve_client(request, snapshot)
        prompt = body.get("prompt")
        if isinstance(prompt, str):
            messages = [{"role": "user", "content": prompt}]
        elif isinstance(prompt, list):
            messages = [{"role": "user", "content": "".join(str(p) for p in prompt)}]
        else:
            raise HTTPException(status_code=400, detail="prompt must be a string or list")
        chat_body = {k: v for k, v in body.items() if k not in ("prompt",)}
        chat_body["messages"] = messages
        chat_req = ChatRequest(**chat_body)
        requirements = _normalize_requirements(request.headers.get("x-polygate-require", ""))
        budget_ticket = await _enforce_client(
            client_name,
            policy,
            chat_req.model,
            snapshot,
            chat_req.model_dump(exclude_none=True),
            request=request,
        )
        return await _handle_chat(
            chat_req,
            client_name,
            snapshot,
            budget_ticket,
            requirements,
            request=request,
            policy=policy,
        )

    @app.post("/v1/audio/transcriptions")
    async def transcriptions(request: Request):
        return await _handle_audio_multipart(
            request,
            endpoint="/v1/audio/transcriptions",
            allowed_kinds={"audio"},
            url_attr="transcriptions_url",
        )

    @app.post("/v1/audio/translations")
    async def translations(request: Request):
        return await _handle_audio_multipart(
            request,
            endpoint="/v1/audio/translations",
            allowed_kinds={"translation", "audio"},
            url_attr="translations_url",
        )

    @app.post("/v1/audio/speech")
    async def speech(body: SpeechRequest, request: Request):
        snapshot = state.current
        client_name, policy = _resolve_client(request, snapshot)
        budget_ticket = await _enforce_client(
            client_name,
            policy,
            body.model,
            snapshot,
            body.model_dump(exclude_none=True),
            completion_is_relevant=False,
            request=request,
        )
        return await _handle_binary_protocol(
            body,
            endpoint="/v1/audio/speech",
            allowed_kinds={"speech", "audio"},
            url_attr="speech_url",
            client_name=client_name,
            snapshot=snapshot,
            budget_ticket=budget_ticket,
            policy=policy,
        )

    configure_otel(app)
    return app
