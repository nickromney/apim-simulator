"""`context.Tracing` says whether this request is being traced."""

from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import GatewayConfig, RouteConfig
from app.main import create_app

POLICY = (
    "<policies><inbound>"
    '<set-header name="x-tracing" exists-action="override"><value>@(context.Tracing.ToString())</value></set-header>'
    "</inbound><backend><forward-request /></backend><outbound /></policies>"
)


@pytest.mark.parametrize(("requested", "seen"), [(False, "False"), (True, "True")])
def test_context_tracing_follows_the_trace_request(requested: bool, seen: str) -> None:
    sent: list[httpx.Request] = []

    def backend(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200)

    config = GatewayConfig(
        allow_anonymous=True,
        routes=[
            RouteConfig(name="r", path_prefix="/api", upstream_base_url="http://backend.example", policies_xml=POLICY)
        ],
        trace_enabled=True,
        trace_allow_unauthenticated=True,
    )
    app = create_app(config=config, http_client=httpx.AsyncClient(transport=httpx.MockTransport(backend)))
    with TestClient(app) as client:
        reply = client.get("/api/x", headers={"x-apim-trace": "true"} if requested else {})

    assert reply.status_code == 200
    assert ("x-apim-trace-id" in reply.headers) is requested
    assert sent[0].headers["x-tracing"] == seen
