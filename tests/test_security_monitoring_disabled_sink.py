"""SecurityMonitoringMiddleware works out an event only for a sink that records it.

A disabled sink's record_event returns at once, so the event it was handed
never reached anything. The middleware now skips building it for such a sink;
an enabled sink, the one in place at the end of the request, and the
management-path rule that keeps the sink seen at the start must all still get
exactly the events they got before.
"""

from __future__ import annotations

from types import SimpleNamespace

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from starlette.responses import Response

from app import security_monitoring
from app.security_monitoring import SecurityAuditSink, SecurityMonitoringMiddleware
from app.security_settings import SecurityObservabilityConfig


class _Recording:
    def __init__(self, enabled: bool) -> None:
        self.settings = SimpleNamespace(enabled=enabled)
        self.events: list[tuple] = []

    def record_event(self, kind, actor, method, path, status, *, reason="", metadata=None):
        if self.settings.enabled:
            self.events.append((kind, actor, method, path, status, reason, metadata))


def _app(sink, *, swap_to=None) -> FastAPI:
    app = FastAPI()
    app.state.security_audit_sink = sink

    @app.get("/{path:path}")
    async def anything(request: Request, path: str) -> Response:
        if swap_to is not None:
            request.app.state.security_audit_sink = swap_to
        request.state.apim_result_reason = "reason"
        return Response(status_code=401 if path == "deny" else 200)

    app.add_middleware(SecurityMonitoringMiddleware)
    return app


def test_a_disabled_sink_is_not_handed_events(monkeypatch) -> None:
    built = []
    real = security_monitoring._record_request
    monkeypatch.setattr(security_monitoring, "_record_request", lambda *args: (built.append(args), real(*args)))
    with TestClient(_app(_Recording(enabled=False))) as client:
        client.get("/api/echo")
        client.get("/deny")
    assert built == []


def test_enabled_sinks_get_the_same_events(tmp_path) -> None:
    enabled = _Recording(enabled=True)
    with TestClient(_app(enabled)) as client:
        client.get("/api/echo")
        client.get("/deny")
    assert [event[0] for event in enabled.events] == ["gateway_request", "authentication_failure"]
    assert enabled.events[0] == (
        "gateway_request",
        "client:testclient",
        "GET",
        "/api/echo",
        200,
        "reason",
        {"route": "/api/echo"},
    )

    # A sink swapped in during the request is the one that records, enabled or not.
    later = _Recording(enabled=True)
    with TestClient(_app(_Recording(enabled=False), swap_to=later)) as client:
        client.get("/api/echo")
    assert [event[3] for event in later.events] == ["/api/echo"]

    # On a management path the sink seen at the start keeps recording when it was enabled.
    first = SecurityAuditSink(SecurityObservabilityConfig(enabled=True, database_path=str(tmp_path / "a.sqlite")))
    with TestClient(_app(first, swap_to=_Recording(enabled=False))) as client:
        client.get("/apim/health")
    assert [event["path"] for event in first.events()] == ["/apim/health"]
