"""A gateway with `proxy_streaming` off, in front of a backend on a real connection.

HTTPX's mock transport hands over a body that can be read any number of times.
A body from a socket can be read once, and reading it again spun forever.
"""

from __future__ import annotations

import gzip
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import ClassVar

import httpx
import pytest
import uvicorn

from app.config import GatewayConfig, RouteConfig
from app.main import create_app

TEXT = b'{"answer": "pong"}'


class _Backend(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    calls: ClassVar[list[str]] = []

    def do_GET(self) -> None:
        self.calls.append(self.path)
        zipped = self.path.endswith("/gzip")
        body = gzip.compress(TEXT) if zipped else TEXT
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        if zipped:
            self.send_header("Content-Encoding", "gzip")
        short = self.path.endswith("/cut")
        self.send_header("Content-Length", str(len(body) + (10 if short else 0)))
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = short

    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture
def gateway(request: pytest.FixtureRequest) -> Iterator[httpx.Client]:
    """The gateway served in a thread: if it spins, the caller's timeout fails the test instead of hanging it."""
    _Backend.calls = []
    backend = ThreadingHTTPServer(("127.0.0.1", 0), _Backend)
    threading.Thread(target=backend.serve_forever, daemon=True).start()
    route = RouteConfig(
        name="r", path_prefix="/api", upstream_base_url=f"http://127.0.0.1:{backend.server_port}", policies_xml=None
    )
    config = GatewayConfig(allow_anonymous=True, proxy_streaming=request.param, proxy_max_attempts=2, routes=[route])
    server = uvicorn.Server(uvicorn.Config(create_app(config=config), host="127.0.0.1", port=0, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        thread.join(0.01)
        assert thread.is_alive(), "the gateway did not start"
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=5) as client:
            yield client
    finally:
        server.should_exit = True
        thread.join(5)
        backend.shutdown()
        backend.server_close()


both = pytest.mark.parametrize("gateway", [False, True], indirect=True, ids=["buffered", "streamed"])


@both
def test_a_reply_is_relayed_and_the_gateway_still_answers(gateway: httpx.Client) -> None:
    for _ in range(2):
        reply = gateway.get("/api/plain")
        assert (reply.status_code, reply.content) == (200, TEXT)
    assert gateway.get("/apim/health").status_code == 200


@both
def test_a_compressed_reply_reaches_the_caller_still_compressed(gateway: httpx.Client) -> None:
    with gateway.stream("GET", "/api/gzip", headers={"accept-encoding": "gzip"}) as reply:
        assert reply.headers["content-encoding"] == "gzip"
        raw = b"".join(reply.iter_raw())
    assert gzip.decompress(raw) == TEXT


@pytest.mark.parametrize("gateway", [False], indirect=True, ids=["buffered"])
def test_a_backend_that_fails_mid_body_is_tried_again(gateway: httpx.Client) -> None:
    assert gateway.get("/api/cut").status_code >= 500
    assert len(_Backend.calls) == 2
    assert gateway.get("/api/plain").content == TEXT
