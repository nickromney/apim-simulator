"""A query sent with raw non-ASCII bytes, through whole gateway requests.

A test client always escapes the query, so each request is sent as ASGI would
deliver the raw bytes. A live gateway forwarded `?a=é` sent as raw UTF-8 as
`?a=%C3%A9`, the same as the escaped form (2026-12-11,
tests/fixtures/azure_batch2_2026-12-11.json, `fwd` calls `plain unicode_raw`,
`rw1 unicode_raw` and `qnew unicode_raw`).
"""

from __future__ import annotations

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import GatewayConfig, RouteConfig
from app.main import create_app

_ECHO_POLICY = """
<policies>
  <inbound>
    <set-header name="X-Url" exists-action="override"><value>@(context.Request.Url.ToString())</value></set-header>
    <set-header name="X-Original" exists-action="override">
      <value>@(context.Request.OriginalUrl.ToString())</value>
    </set-header>
    <set-header name="X-Q" exists-action="override">
      <value>@(context.Request.Url.Query.GetValueOrDefault("q", "none"))</value>
    </set-header>
  </inbound>
  <backend><forward-request /></backend>
</policies>
"""


def _config(policy: str | None, *, tracing: bool) -> GatewayConfig:
    return GatewayConfig(
        allow_anonymous=True,
        routes=[
            RouteConfig(
                name="raw-query",
                path_prefix="/api",
                upstream_base_url="http://backend.example:8080",
                policies_xml=policy,
            )
        ],
        proxy_streaming=False,
        trace_enabled=tracing,
        trace_allow_unauthenticated=tracing,
    )


def _send(query: bytes, *, policy: str | None = None, tracing: bool = False) -> tuple[int, list[httpx.Request], dict]:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, text="ok")

    sent: list[dict] = []

    async def receive() -> dict:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict) -> None:
        sent.append(message)

    headers = [(b"host", b"gateway.test")]
    if tracing:
        headers.append((b"x-apim-trace", b"true"))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/api/r",
        "raw_path": b"/api/r",
        "query_string": query,
        "headers": headers,
        "client": ("192.0.2.4", 50000),
        "server": ("gateway.test", 80),
        "root_path": "",
    }
    app = create_app(
        config=_config(policy, tracing=tracing), http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    with TestClient(app, raise_server_exceptions=False) as client:
        client.portal.call(client.app, scope, receive, send)  # type: ignore[union-attr]
        start = next(message for message in sent if message["type"] == "http.response.start")
        reply_headers = {name.decode("latin-1"): value.decode("latin-1") for name, value in start["headers"]}
        trace = {}
        trace_id = reply_headers.get("x-apim-trace-id")
        if tracing and trace_id:
            trace = client.get(f"/apim/trace/{trace_id}").json()
    return start["status"], seen, {"headers": reply_headers, "trace": trace}


@pytest.mark.parametrize("tracing", [False, True])
@pytest.mark.parametrize(
    ("query", "forwarded"),
    [
        (b"q=\xc3\xa9", b"q=%C3%A9"),  # raw UTF-8: as the escaped form, as a live gateway sent it
        (b"q=%C3%A9", b"q=%C3%A9"),
        (b"\xc3\xa9=1&b=2", b"%C3%A9=1&b=2"),
        (b"q=\xe9", b"q=%E9"),  # not UTF-8: the byte escaped, not a 500
        (b"q=\xff\xfe&x=%2F", b"q=%FF%FE&x=%2F"),
    ],
)
def test_raw_query_bytes_reach_the_backend_escaped_once(query: bytes, forwarded: bytes, tracing: bool) -> None:
    status, seen, _ = _send(query, tracing=tracing)

    assert status == 200
    assert seen[0].url.raw_path == b"/r?" + forwarded


@pytest.mark.parametrize("tracing", [False, True])
def test_raw_utf8_reads_in_expressions_as_the_escaped_form_does(tracing: bool) -> None:
    raw_status, raw_seen, raw = _send(b"q=\xc3\xa9", policy=_ECHO_POLICY, tracing=tracing)
    pct_status, pct_seen, pct = _send(b"q=%C3%A9", policy=_ECHO_POLICY, tracing=tracing)

    assert raw_status == pct_status == 200
    assert raw_seen[0].url.raw_path == pct_seen[0].url.raw_path == b"/r?q=%C3%A9"
    for name in ("x-url", "x-original", "x-q"):
        assert raw_seen[0].headers[name] == pct_seen[0].headers[name], name
    # Url.Query values are shown still escaped, as a live gateway showed `%C3%A9` sent escaped.
    assert raw_seen[0].headers["x-q"] == "%C3%A9"


@pytest.mark.parametrize("tracing", [False, True])
def test_a_query_byte_that_is_not_utf8_is_read_without_raising(tracing: bool) -> None:
    status, seen, result = _send(b"q=\xe9", policy=_ECHO_POLICY, tracing=tracing)

    assert status == 200
    assert seen[0].url.raw_path == b"/r?q=%E9"
    assert seen[0].headers["x-q"] == "%E9"
    if tracing:
        assert "q=%E9" in json.dumps(result["trace"])


@pytest.mark.parametrize("tracing", [False, True])
def test_set_query_parameter_and_rewrite_uri_keep_a_raw_value_escaped_once(tracing: bool) -> None:
    policy = """
    <policies>
      <inbound>
        <rewrite-uri template="/other?z=1" copy-unmatched-params="true" />
        <set-query-parameter name="n" exists-action="override"><value>é</value></set-query-parameter>
      </inbound>
      <backend><forward-request /></backend>
    </policies>
    """
    status, seen, _ = _send(b"q=\xc3\xa9&r=\xe9", policy=policy, tracing=tracing)

    assert status == 200
    assert seen[0].url.raw_path == b"/other?z=1&q=%C3%A9&r=%E9&n=%C3%A9"


def test_a_preflight_with_a_query_byte_that_is_not_utf8_is_answered() -> None:
    """The preflight answer is built before the pipeline runs, so it needs the same reading of the query."""
    policy = (
        "<policies><inbound><cors><allowed-origins><origin>http://a.test</origin></allowed-origins>"
        "<allowed-methods><method>GET</method></allowed-methods></cors></inbound>"
        "<backend><forward-request /></backend></policies>"
    )
    app = create_app(
        config=_config(policy, tracing=False),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200))),
    )
    sent: list[dict] = []

    async def receive() -> dict:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "OPTIONS",
        "scheme": "http",
        "path": "/api/r",
        "raw_path": b"/api/r",
        "query_string": b"q=\xe9",
        "headers": [
            (b"host", b"gateway.test"),
            (b"origin", b"http://a.test"),
            (b"access-control-request-method", b"GET"),
        ],
        "client": ("192.0.2.4", 50000),
        "server": ("gateway.test", 80),
        "root_path": "",
    }
    with TestClient(app, raise_server_exceptions=False) as client:
        client.portal.call(client.app, scope, receive, send)
    assert [message["status"] for message in sent if message["type"] == "http.response.start"] == [200]
