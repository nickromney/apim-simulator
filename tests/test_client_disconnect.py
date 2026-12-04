"""What the gateway does when the client goes away mid-request.

The observability middleware is plain ASGI, so handlers read the server's own
`receive` channel and write to its `send`. These tests drive the whole app
over raw ASGI and pin three disconnects: while the request body is still
arriving, while a streamed response is being sent (reported on `receive`, as
servers before ASGI spec 2.4 do), and the same reported by a failing `send`
(spec 2.4). The outcomes match the `@app.middleware("http")` version, except
that a failing `send` now surfaces as `ClientDisconnect` instead of `OSError`.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx
from starlette.requests import ClientDisconnect

from app.config import GatewayConfig, RouteConfig
from app.main import create_app
from app.telemetry import get_correlation_id

_CHUNKS = 50
_STREAMING_POLICY = (
    "<policies><inbound><base /></inbound>"
    '<backend><forward-request buffer-response="false" /></backend>'
    "<outbound><base /></outbound></policies>"
)


class _Records(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.messages: list[tuple[str, bool]] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append((record.getMessage(), bool(record.exc_info)))


def _backend(upstream: dict[str, Any]):
    class _SlowBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            for index in range(_CHUNKS):
                upstream["chunks"] += 1
                yield b"chunk-%d\n" % index
                await asyncio.sleep(0.005)

        async def aclose(self) -> None:
            upstream["closed"] = True

    def backend(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=_SlowBody(), headers={"content-type": "text/plain"})

    return backend


class _Client:
    """The server side of one connection: scripted `receive`, recording `send`."""

    def __init__(self, request_messages: list[dict[str, Any]], send_fails_after: int | None) -> None:
        self.pending = list(request_messages)
        self.send_fails_after = send_fails_after
        self.sent: list[dict[str, Any]] = []
        self.body_sent = asyncio.Event()

    def count(self, message_type: str) -> int:
        return sum(1 for message in self.sent if message["type"] == message_type)

    async def receive(self) -> dict[str, Any]:
        if self.pending:
            return self.pending.pop(0)
        await self.body_sent.wait()
        return {"type": "http.disconnect"}

    async def send(self, message: dict[str, Any]) -> None:
        if message["type"] == "http.response.body":
            if self.send_fails_after is not None and self.count("http.response.body") >= self.send_fails_after:
                raise OSError("client went away")
            self.body_sent.set()
        self.sent.append(message)


def _scope(method: str, spec_version: str) -> dict[str, Any]:
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": spec_version},
        "http_version": "1.1",
        "method": method,
        "path": "/api/items",
        "raw_path": b"/api/items",
        "root_path": "",
        "scheme": "http",
        "query_string": b"",
        "headers": [(b"host", b"gateway.test")],
        "client": ("127.0.0.1", 50000),
        "server": ("gateway.test", 80),
        "state": {},
    }


async def _run(
    *, method: str, request_messages: list[dict[str, Any]], spec_version: str, send_fails_after: int | None = None
) -> dict[str, Any]:
    """Send one request; once `request_messages` run out, `receive` waits for a body chunk, then disconnects."""
    upstream = {"closed": False, "chunks": 0}
    route = RouteConfig(
        name="stream", path_prefix="/api", upstream_base_url="http://backend.test", policies_xml=_STREAMING_POLICY
    )
    cfg = GatewayConfig(allow_anonymous=True, proxy_streaming=True, routes=[route])
    records = _Records()
    connection = _Client(request_messages, send_fails_after)
    error: BaseException | None = None
    async with httpx.AsyncClient(transport=httpx.MockTransport(_backend(upstream))) as client:
        app = create_app(config=cfg, http_client=client)
        async with app.router.lifespan_context(app):
            app.state.telemetry.logger.addHandler(records)
            try:
                call = app(_scope(method, spec_version), connection.receive, connection.send)
                await asyncio.wait_for(call, timeout=5)
            except Exception as exc:  # noqa: BLE001 - the tests assert on whatever reaches the server
                error = exc
            finally:
                app.state.telemetry.logger.removeHandler(records)
            await asyncio.sleep(0.05)
            statuses = [event["status_code"] for event in app.state.monitoring_store.requests]
    return {
        "error": error,
        "start_statuses": [
            message["status"] for message in connection.sent if message["type"] == "http.response.start"
        ],
        "bodies": connection.count("http.response.body"),
        "statuses": statuses,
        "logs": [entry for entry in records.messages if entry[0].startswith("request ")],
        "upstream": upstream,
        "correlation_id_after": get_correlation_id(),
    }


def test_disconnect_while_the_request_body_arrives_is_recorded_once_as_a_failure() -> None:
    result = asyncio.run(
        _run(
            method="POST",
            request_messages=[
                {"type": "http.request", "body": b"part", "more_body": True},
                {"type": "http.disconnect"},
            ],
            spec_version="2.3",
        )
    )

    assert isinstance(result["error"], ClientDisconnect)
    assert result["statuses"] == [500]
    assert result["logs"] == [("request failed", True)]
    assert result["upstream"]["chunks"] == 0
    assert result["correlation_id_after"] is None


def test_disconnect_reported_on_receive_stops_a_streamed_response_and_closes_the_upstream() -> None:
    result = asyncio.run(
        _run(
            method="GET",
            request_messages=[{"type": "http.request", "body": b"", "more_body": False}],
            spec_version="2.3",
        )
    )

    assert result["error"] is None
    assert result["start_statuses"] == [200]
    assert result["statuses"] == [200]
    assert result["logs"] == [("request completed", False)]
    assert 1 <= result["bodies"] < _CHUNKS
    assert result["upstream"]["chunks"] < _CHUNKS
    assert result["upstream"]["closed"] is True
    assert result["correlation_id_after"] is None


def test_disconnect_reported_by_send_stops_a_streamed_response_and_keeps_the_recorded_status() -> None:
    result = asyncio.run(
        _run(
            method="GET",
            request_messages=[{"type": "http.request", "body": b"", "more_body": False}],
            spec_version="2.4",
            send_fails_after=2,
        )
    )

    # Starlette turns the failing send into ClientDisconnect; nothing rewraps it on the way out.
    assert isinstance(result["error"], ClientDisconnect)
    assert result["start_statuses"] == [200]
    assert result["statuses"] == [200]
    assert result["logs"] == [("request completed", False)]
    assert result["bodies"] == 2
    assert result["upstream"]["chunks"] < _CHUNKS
    assert result["upstream"]["closed"] is True
    assert result["correlation_id_after"] is None
