"""The request observation is taken once, when the response starts.

`_ObservabilityMiddleware` is plain ASGI. These tests drive it with small
inner apps to pin what the `@app.middleware("http")` version did: when the
metric, monitoring record and access log line are written, what a failure
records, and which response headers it adds.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest

from app.config import GatewayConfig
from app.main import _ObservabilityMiddleware, _reset_runtime_stores, create_app
from app.telemetry import get_correlation_id


class _Records(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.messages: list[tuple[str, bool]] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append((record.getMessage(), bool(record.exc_info)))


def _drive(inner, *, emit_headers: bool = False, headers: list[tuple[bytes, bytes]] | None = None) -> dict[str, Any]:
    app = create_app(config=GatewayConfig(allow_anonymous=True, emit_simulator_response_headers=emit_headers))
    _reset_runtime_stores(app)
    # Startup normally sets this; the middleware reads it for the header switch.
    app.state.gateway_config = GatewayConfig(allow_anonymous=True, emit_simulator_response_headers=emit_headers)
    records = _Records()
    app.state.telemetry.logger.addHandler(records)
    sent: list[dict[str, Any]] = []
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/orders/1",
        "root_path": "",
        "scheme": "http",
        "query_string": b"",
        "headers": headers or [],
        "client": ("127.0.0.1", 50000),
        "server": ("gateway.test", 80),
        "app": app,
        "state": {},
    }

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    error: BaseException | None = None
    try:
        asyncio.run(_ObservabilityMiddleware(inner, telemetry=app.state.telemetry)(scope, receive, send))
    except Exception as exc:  # noqa: BLE001 - the tests assert on whatever the middleware lets through
        error = exc
    finally:
        app.state.telemetry.logger.removeHandler(records)
    store = app.state.monitoring_store
    return {
        "sent": sent,
        "error": error,
        "statuses": [event["status_code"] for event in store.requests],
        "logs": records.messages,
        "store": store,
    }


def test_observation_is_recorded_when_the_response_starts_not_when_the_body_ends() -> None:
    seen: dict[str, Any] = {}

    async def inner(scope, receive, send) -> None:
        seen["correlation_id"] = get_correlation_id()
        await send({"type": "http.response.start", "status": 202, "headers": [(b"content-type", b"text/plain")]})
        seen["recorded_before_body"] = [event["status_code"] for event in scope["app"].state.monitoring_store.requests]
        await send({"type": "http.response.body", "body": b"part", "more_body": True})
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    result = _drive(inner, headers=[(b"x-correlation-id", b"corr-test")])

    assert result["error"] is None
    assert seen == {"correlation_id": "corr-test", "recorded_before_body": [202]}
    assert result["statuses"] == [202]
    assert result["logs"] == [("request completed", False)]
    assert [message["type"] for message in result["sent"]] == [
        "http.response.start",
        "http.response.body",
        "http.response.body",
    ]
    assert get_correlation_id() is None


def test_failure_before_the_response_starts_is_recorded_as_500_and_raised() -> None:
    async def inner(scope, receive, send) -> None:
        raise ValueError("handler broke")

    result = _drive(inner)

    assert isinstance(result["error"], ValueError)
    assert result["statuses"] == [500]
    assert result["logs"] == [("request failed", True)]
    assert result["sent"] == []


def test_failure_after_the_response_starts_keeps_the_status_already_recorded() -> None:
    async def inner(scope, receive, send) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        raise ValueError("stream broke")

    result = _drive(inner)

    assert isinstance(result["error"], ValueError)
    assert result["statuses"] == [200]
    assert result["logs"] == [("request completed", False)]


def test_an_app_that_sends_nothing_is_a_recorded_failure() -> None:
    async def inner(scope, receive, send) -> None:
        return None

    result = _drive(inner)

    assert isinstance(result["error"], RuntimeError)
    assert str(result["error"]) == "No response returned."
    assert result["statuses"] == [500]
    assert result["logs"] == [("request failed", True)]


@pytest.mark.parametrize(
    ("emit_headers", "downstream", "expected"),
    [
        (False, [], []),
        (True, [], [(b"x-correlation-id", b"corr-test")]),
        (True, [(b"x-correlation-id", b"from-handler")], [(b"x-correlation-id", b"from-handler")]),
    ],
)
def test_correlation_header_is_added_only_when_enabled_and_absent(emit_headers, downstream, expected) -> None:
    async def inner(scope, receive, send) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": list(downstream)})
        await send({"type": "http.response.body", "body": b""})

    result = _drive(inner, emit_headers=emit_headers, headers=[(b"x-correlation-id", b"corr-test")])

    assert result["sent"][0]["headers"] == expected


def test_debug_headers_are_copied_onto_the_response() -> None:
    async def inner(scope, receive, send) -> None:
        scope["state"]["debug_response_header"] = ("Apim-Debug-Authorization-Invalid", "Unknown debug credential")
        scope["state"]["debug_authorized"] = True
        await send({"type": "http.response.start", "status": 200, "headers": [(b"x-apim-trace-id", b"t-1")]})
        await send({"type": "http.response.body", "body": b""})

    result = _drive(inner)

    assert result["sent"][0]["headers"] == [
        (b"x-apim-trace-id", b"t-1"),
        (b"apim-debug-authorization-invalid", b"Unknown debug credential"),
        (b"apim-trace-id", b"t-1"),
    ]
