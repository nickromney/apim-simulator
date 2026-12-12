"""The served protocol keeps the caller's header spellings for context.Request.Headers."""

from __future__ import annotations

import json
import socket
import threading
import time

import httpx
import uvicorn
from fastapi.testclient import TestClient

from app.config import GatewayConfig, RouteConfig
from app.http_protocol import RAW_HEADER_NAMES, SpellingH11Protocol
from app.main import create_app


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _send_raw(port: int, request: bytes) -> bytes:
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(request)
        chunks = []
        while chunk := sock.recv(65536):
            chunks.append(chunk)
    return b"".join(chunks)


def test_the_server_puts_header_names_as_sent_in_the_scope() -> None:
    async def app(scope, receive, send) -> None:
        if scope["type"] != "http":
            return
        names = [name.decode() for name in scope.get(RAW_HEADER_NAMES, [])]
        body = json.dumps(names).encode()
        headers = [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]
        await send({"type": "http.response.start", "status": 200, "headers": headers})
        await send({"type": "http.response.body", "body": body})

    port = _free_port()
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, http=SpellingH11Protocol, log_level="error")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for _ in range(500):
            if server.started:
                break
            time.sleep(0.01)
        reply = _send_raw(
            port,
            b"GET / HTTP/1.1\r\nHost: x\r\nx-lower-name: a\r\nX-UPPER-NAME: b\r\nX-MiXed-Name: c\r\nConnection: close\r\n\r\n",
        )
    finally:
        server.should_exit = True
        thread.join(timeout=5)

    assert json.loads(reply.split(b"\r\n\r\n", 1)[1]) == [
        "Host",
        "x-lower-name",
        "X-UPPER-NAME",
        "X-MiXed-Name",
        "Connection",
    ]


def test_context_request_headers_shows_the_callers_spelling() -> None:
    """2026-12-11: a live gateway listed x-lower-name, X-UPPER-NAME and X-MiXed-Name as sent."""
    policy = (
        "<policies><inbound><base />"
        '<set-header name="X-Ctx" exists-action="override"><value>'
        '@(string.Join("|", context.Request.Headers.Select(h => h.Key)))'
        "</value></set-header></inbound><backend><base /></backend><outbound><base /></outbound>"
        "<on-error><base /></on-error></policies>"
    )
    seen: list[str] = []

    def backend(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["x-ctx"])
        return httpx.Response(200)

    config = GatewayConfig(
        allow_anonymous=True,
        routes=[
            RouteConfig(name="r", path_prefix="/api", upstream_base_url="http://backend.test", policies_xml=policy)
        ],
    )
    gateway = create_app(config=config, http_client=httpx.AsyncClient(transport=httpx.MockTransport(backend)))

    async def spelling_server(scope, receive, send) -> None:
        # What SpellingH11Protocol adds; the test client lower-cases names before the app sees them.
        if scope["type"] == "http":
            scope[RAW_HEADER_NAMES] = [b"x-lower-name", b"X-UPPER-NAME", b"X-MiXed-Name", b"x-d", b"X-D"]
        await gateway(scope, receive, send)

    with TestClient(spelling_server) as client:
        client.get(
            "/api/x",
            headers=[("x-lower-name", "a"), ("X-UPPER-NAME", "b"), ("X-MiXed-Name", "c"), ("x-d", "1"), ("X-D", "2")],
        )

    names = seen[0].split("|")
    assert {"x-lower-name", "X-UPPER-NAME", "X-MiXed-Name", "x-d"} <= set(names)
    assert "X-D" not in names


def test_without_recorded_spellings_names_are_capitalised() -> None:
    policy = (
        "<policies><inbound><base />"
        '<set-header name="X-Ctx" exists-action="override"><value>'
        '@(string.Join("|", context.Request.Headers.Select(h => h.Key)))'
        "</value></set-header></inbound><backend><base /></backend><outbound><base /></outbound>"
        "<on-error><base /></on-error></policies>"
    )
    seen: list[str] = []

    def backend(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["x-ctx"])
        return httpx.Response(200)

    config = GatewayConfig(
        allow_anonymous=True,
        routes=[
            RouteConfig(name="r", path_prefix="/api", upstream_base_url="http://backend.test", policies_xml=policy)
        ],
    )
    with TestClient(
        create_app(config=config, http_client=httpx.AsyncClient(transport=httpx.MockTransport(backend)))
    ) as client:
        client.get("/api/x", headers={"x-lower-name": "a"})

    assert "X-Lower-Name" in seen[0].split("|")
