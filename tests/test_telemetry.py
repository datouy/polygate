"""Structured logging safety tests."""

import json
import logging

from polygate.telemetry import JsonFormatter, access_log, configure_logging, configure_otel


def test_json_access_log_has_stable_fields_and_no_credentials(caplog):
    caplog.set_level(logging.INFO, logger="polygate.access")
    access_log(
        request_id="req-1",
        method="post",
        path="/v1/chat/completions",
        status_code=200,
        latency_ms=12.3456,
        client_ip="127.0.0.1",
        user_agent="test-client",
    )
    record = next(item for item in caplog.records if item.name == "polygate.access")
    payload = json.loads(JsonFormatter().format(record))
    assert payload["event"] == "http_request"
    assert payload["request_id"] == "req-1"
    assert payload["method"] == "POST"
    assert payload["status"] == 200
    assert payload["latency_ms"] == 12.346
    assert "authorization" not in payload
    assert "body" not in payload
    assert "api_key" not in payload


def test_logging_configuration_can_switch_to_text():
    assert configure_logging(level="DEBUG", output_format="text") == "text"
    assert configure_logging(level="INFO", output_format="json") == "json"


def test_otel_is_opt_in(monkeypatch):
    class DummyApp:
        pass

    monkeypatch.delenv("POLYGATE_OTEL_ENABLED", raising=False)
    assert configure_otel(DummyApp()) is False
