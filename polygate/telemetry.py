"""Structured access logging and optional OpenTelemetry instrumentation."""

from __future__ import annotations

import json
import logging
import os
import time
from typing import Any

_HANDLER_MARKER = "_polygate_telemetry_handler"


class JsonFormatter(logging.Formatter):
    """One JSON object per line with a stable access-log schema."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created)) + f".{int(record.msecs):03d}Z",
            "level": record.levelname.lower(),
            "logger": record.name,
            "message": record.getMessage(),
        }
        structured = getattr(record, "structured", None)
        if isinstance(structured, dict):
            payload.update(structured)
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)


class KeyValueFormatter(logging.Formatter):
    """Compact text formatter for operators who explicitly disable JSON."""

    def format(self, record: logging.LogRecord) -> str:
        base = f"{self.formatTime(record, self.datefmt)} {record.levelname.lower()} {record.name} {record.getMessage()}"
        structured = getattr(record, "structured", None)
        if isinstance(structured, dict):
            fields = " ".join(
                f"{key}={json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list)) else value}"
                for key, value in sorted(structured.items())
            )
            return f"{base} {fields}".rstrip()
        return base


def configure_logging(level: str | None = None, output_format: str | None = None) -> str:
    """Configure the polygate logger and return the effective format."""
    selected_format = (output_format or os.environ.get("POLYGATE_LOG_FORMAT", "json")).strip().lower()
    if selected_format not in {"json", "text"}:
        selected_format = "json"
    logger = logging.getLogger("polygate")
    selected_level = (level or os.environ.get("POLYGATE_LOG_LEVEL", "INFO")).upper()
    logger.setLevel(getattr(logging, selected_level, logging.INFO))
    for handler in list(logger.handlers):
        if getattr(handler, _HANDLER_MARKER, False):
            logger.removeHandler(handler)
            handler.close()
    handler = logging.StreamHandler()
    setattr(handler, _HANDLER_MARKER, True)
    handler.setFormatter(JsonFormatter() if selected_format == "json" else KeyValueFormatter())
    logger.addHandler(handler)
    logger.propagate = False
    return selected_format


def access_log(
    *,
    request_id: str,
    method: str,
    path: str,
    status_code: int,
    latency_ms: float,
    client_ip: str = "",
    user_agent: str = "",
    event: str = "http_request",
) -> None:
    """Emit allow-listed request metadata; never log bodies or auth headers."""
    logging.getLogger("polygate.access").info(
        "request",
        extra={
            "structured": {
                "event": event,
                "request_id": str(request_id),
                "method": str(method).upper(),
                "path": str(path),
                "status": int(status_code),
                "latency_ms": round(float(latency_ms), 3),
                "client_ip": str(client_ip or "")[:128],
                "user_agent": str(user_agent or "")[:200],
            }
        },
    )


def configure_otel(app) -> bool:
    """Instrument FastAPI when explicitly enabled and the package exists."""
    enabled = os.environ.get("POLYGATE_OTEL_ENABLED", "").strip().lower() in {"1", "true", "yes", "on"}
    if not enabled:
        return False
    try:
        from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
    except ImportError:
        logging.getLogger("polygate.telemetry").warning(
            "POLYGATE_OTEL_ENABLED is set but opentelemetry-instrumentation-fastapi is not installed; tracing stays disabled"
        )
        return False
    try:
        FastAPIInstrumentor.instrument_app(app)
        logging.getLogger("polygate.telemetry").info("OpenTelemetry FastAPI instrumentation enabled")
        return True
    except Exception as exc:
        logging.getLogger("polygate.telemetry").warning("OpenTelemetry initialization failed: %s", exc)
        return False
