"""Headers named in Connection, through whole gateway requests sent as raw ASGI, with tracing on and off.

A live gateway passed a header the caller named in Connection, and TE, to the
backend (2026-12-11, tests/fixtures/azure_batch2_2026-12-11.json, `fwd` calls
`hc Connection names header` and `hc TE trailers`), so the simulator forwards
them although RFC 9110 section 7.6.1 calls them hop-by-hop. A backend's
Connection-named header is not returned to the caller; no live recording
covers that direction.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import GatewayConfig, RouteConfig
from app.main import create_app

_RECORDED = {
    call["label"]: call
    for call in json.loads((Path(__file__).parent / "fixtures" / "azure_batch2_2026-12-11.json").read_text())["fwd"][
        "calls"
    ]
}


def _backend_headers(label: str) -> dict[str, str]:
    head = _RECORDED[label]["backend"][0]["head"].split("\r\n")[1:]
    return {name.lower(): value for name, _, value in (line.partition(": ") for line in head if line)}


def _send(headers: list[tuple[bytes, bytes]], *, tracing: bool) -> tuple[httpx.Request, dict[str, list[str]]]:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            headers=[("connection", "X-Backend-Hop"), ("x-backend-hop", "secret"), ("x-backend-stay", "yes")],
            text="ok",
        )

    sent: list[dict] = []

    async def receive() -> dict:
        return {"type": "http.request", "body": b"x", "more_body": False}

    async def send(message: dict) -> None:
        sent.append(message)

    if tracing:
        headers = [*headers, (b"x-apim-trace", b"true")]
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/api/echo",
        "raw_path": b"/api/echo",
        "query_string": b"",
        "headers": [(b"host", b"gateway.test"), (b"content-length", b"1"), *headers],
        "client": ("192.0.2.4", 50000),
        "server": ("gateway.test", 80),
        "root_path": "",
    }
    config = GatewayConfig(
        allow_anonymous=True,
        routes=[RouteConfig(name="hop", path_prefix="/api", upstream_base_url="http://backend.example:8080")],
        proxy_streaming=False,
        trace_enabled=tracing,
        trace_allow_unauthenticated=tracing,
    )
    app = create_app(config=config, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    with TestClient(app, raise_server_exceptions=False) as client:
        client.portal.call(client.app, scope, receive, send)  # type: ignore[union-attr]
    start = next(message for message in sent if message["type"] == "http.response.start")
    assert start["status"] == 200
    if tracing:
        assert any(name == b"x-apim-trace-id" for name, _ in start["headers"])
    reply: dict[str, list[str]] = {}
    for name, value in start["headers"]:
        reply.setdefault(name.decode("latin-1").lower(), []).append(value.decode("latin-1"))
    return seen[0], reply


@pytest.mark.parametrize("tracing", [False, True])
def test_a_header_the_caller_named_in_connection_reaches_the_backend(tracing: bool) -> None:
    recorded = _backend_headers("hc Connection names header")
    sent, reply = _send(
        [(b"connection", b"close, X-Hop"), (b"x-hop", b"secret"), (b"x-stay", b"yes")],
        tracing=tracing,
    )

    assert recorded["x-hop"] == "secret" and "connection" not in recorded
    assert sent.headers["x-hop"] == "secret"
    assert sent.headers["x-stay"] == "yes"
    assert "connection" not in sent.headers
    assert "x-backend-hop" not in reply
    assert reply["x-backend-stay"] == ["yes"]


@pytest.mark.parametrize("tracing", [False, True])
def test_te_reaches_the_backend_as_a_live_gateway_sent_it(tracing: bool) -> None:
    recorded = _backend_headers("hc TE trailers")
    sent, _ = _send([(b"te", b"trailers, deflate"), (b"connection", b"close")], tracing=tracing)

    assert sent.headers["te"] == recorded["te"] == "trailers,deflate"
    assert "connection" not in sent.headers
