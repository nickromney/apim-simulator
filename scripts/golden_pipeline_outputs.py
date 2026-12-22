"""Emit what a plain proxied call looks like on both sides of the gateway.

Run from the repository root with ``uv run --extra dev python -m
scripts.golden_pipeline_outputs --output /private/tmp/apim-pipeline-golden.json``.

Each case goes through the whole application over raw ASGI, so header bytes,
spellings, duplicates and order reach the gateway exactly as written. The
output records, per case, the request the backend received (method, raw URL,
raw header list in order, body), the reply the caller got (status, raw header
list in order, body) and the monitoring record. Random identifiers and clock
readings are masked. ``--app-root`` loads the ``app`` package from another
source tree, so a frozen copy and the candidate can be compared in separate
processes.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import re
import sys
from pathlib import Path
from typing import Any

_UUID = re.compile(rb"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|(?<=trace-)[0-9a-f]{32}")

_POLICY = (
    "<policies><inbound><base />"
    '<set-header name="X-Policy-Added" exists-action="override"><value>Łódź €</value></set-header>'
    '<set-header name="X-Two" exists-action="append"><value>one</value><value>two</value></set-header>'
    '<set-header name="User-Agent" exists-action="delete" />'
    '<set-query-parameter name="added" exists-action="override"><value>a b/c</value></set-query-parameter>'
    "</inbound><backend><base /></backend><outbound><base />"
    '<set-header name="X-Out" exists-action="override"><value>done</value></set-header>'
    "</outbound><on-error><base /></on-error></policies>"
)


def _big_json() -> bytes:
    items = []
    body = b""
    while len(body) < 16 * 1024:
        items.append({"id": len(items), "name": f"item-{len(items)}", "price": len(items) * 1.25})
        body = json.dumps({"items": items}).encode()
    return body


def _cases() -> list[dict[str, Any]]:
    many = [(f"x-custom-{index:02d}".encode(), f"value-{index}".encode()) for index in range(24)]
    return [
        {"name": "get", "method": "GET", "path": "/api/echo", "query": b"page=2"},
        {"name": "post-small", "method": "POST", "path": "/api/echo", "body": b'{"message":"hello"}'},
        {
            "name": "post-16k",
            "method": "POST",
            "path": "/api/orders",
            "body": _big_json(),
            "headers": [(b"content-type", b"application/json")],
        },
        {"name": "thirty-headers", "method": "GET", "path": "/api/echo", "headers": many},
        {
            "name": "duplicates-and-lists",
            "method": "GET",
            "path": "/api/echo",
            "headers": [
                (b"cookie", b"a=1"),
                (b"cookie", b"b=2"),
                (b"x-list", b"a, b"),
                (b"x-list", b"c"),
                (b"accept", b"text/plain, application/json"),
                (b"authorization", b"Bearer a, b"),
                (b"user-agent", b"ua-one"),
                (b"user-agent", b"ua-two"),
                (b"content-type", b"text/plain"),
                (b"content-type", b"text/html"),
            ],
        },
        {
            "name": "spellings",
            "method": "GET",
            "path": "/api/echo",
            "headers": [(b"x-mixed-case", b"1"), (b"accept-encoding", b"gzip")],
            "raw_names": [b"X-Mixed-CASE", b"Accept-Encoding", b"host"],
        },
        {
            "name": "forwarding",
            "method": "GET",
            "path": "/api/echo",
            "headers": [
                (b"x-forwarded-for", b"203.0.113.7"),
                (b"x-forwarded-host", b"public.example"),
                (b"x-forwarded-proto", b"https"),
                (b"connection", b"keep-alive, x-hop"),
                (b"x-hop", b"drop?"),
                (b"te", b"trailers"),
            ],
        },
        {
            "name": "forwarded-for-already-caller",
            "method": "GET",
            "path": "/api/echo",
            "headers": [(b"x-forwarded-for", b"10.1.1.1, 127.0.0.1")],
        },
        {
            "name": "latin1-and-blank",
            "method": "GET",
            "path": "/api/echo",
            "headers": [
                (b"x-latin", b"caf\xe9"),
                (b"x-utf8", "naïve".encode()),
                (b"x-empty", b""),
                (b"x-space", b"  "),
            ],
        },
        {
            "name": "query-and-path",
            "method": "GET",
            "path": "/api/a//b/%41%2F",
            "raw_path": b"/api/a//b/%41%2F",
            "query": b"q=a%20b&plus=a+b&bare&x=%zz&caf\xc3\xa9=1&",
        },
        {"name": "dot-segments", "method": "GET", "path": "/api/a/../b/./c", "raw_path": b"/api/a/../b/./c"},
        {"name": "head", "method": "HEAD", "path": "/api/echo"},
        {"name": "delete", "method": "DELETE", "path": "/api/echo"},
        {"name": "put-empty", "method": "PUT", "path": "/api/echo", "body": b""},
        {"name": "no-correlation", "method": "GET", "path": "/api/echo", "correlation": False},
        {"name": "backend-cookies", "method": "GET", "path": "/api/echo", "query": b"set-cookie=1"},
        {"name": "backend-empty", "method": "GET", "path": "/api/echo", "query": b"empty=1"},
        {"name": "backend-500", "method": "GET", "path": "/api/echo", "query": b"status=500"},
        {"name": "no-route", "method": "GET", "path": "/nowhere"},
        {
            "name": "policy",
            "method": "POST",
            "path": "/policy/echo",
            "query": b"keep=1",
            "body": b"payload",
            "headers": [(b"user-agent", b"caller-ua"), (b"x-two", b"zero")],
        },
    ]


def _configs() -> dict[str, dict[str, Any]]:
    return {
        "default": {},
        "simulator-headers": {
            "inject_simulator_identity_headers": True,
            "emit_simulator_response_headers": True,
            "propagate_simulator_correlation_id": True,
        },
        "buffered": {"proxy_streaming": False},
    }


def _mask(value: Any) -> Any:
    if isinstance(value, bytes):
        return _UUID.sub(b"<id>", value).decode("latin-1")
    if isinstance(value, str):
        return _mask(value.encode("latin-1", "backslashreplace"))
    if isinstance(value, (list, tuple)):
        return [_mask(item) for item in value]
    if isinstance(value, dict):
        return {key: _mask(item) for key, item in value.items()}
    return value


def _backend_reply(request: Any, seen: list[dict[str, Any]]):
    import httpx

    seen.append(
        {
            "method": request.method,
            "url": bytes(request.url.raw_path),
            "host": request.url.host,
            "scheme": request.url.scheme,
            "headers": [[name, value] for name, value in request.headers.raw],
            "body_sha256": hashlib.sha256(request.content).hexdigest(),
            "body_length": len(request.content),
        }
    )
    query = request.url.query
    headers = [(b"content-type", b"application/json"), (b"x-backend", b"one"), (b"X-Backend", b"two")]
    if b"set-cookie=1" in query:
        headers += [(b"set-cookie", b"session=abc; Path=/"), (b"set-cookie", b"other=1")]
    if b"empty=1" in query:
        return httpx.Response(200, headers=[(b"content-length", b"0"), (b"content-type", b"text/plain")])
    status = 500 if b"status=500" in query else 200
    return httpx.Response(status, content=request.content or b"{}", headers=headers)


def _case_scope(case: dict[str, Any], body: bytes) -> dict[str, Any]:
    headers = [(b"host", b"gateway.test")]
    if case.get("correlation", True):
        headers.append((b"x-correlation-id", b"golden"))
    headers += case.get("headers", [])
    if body or case["method"] in {"POST", "PUT"}:
        headers.append((b"content-length", str(len(body)).encode()))
    scope: dict[str, Any] = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": case["method"],
        "scheme": "http",
        "path": case["path"],
        "raw_path": case.get("raw_path", case["path"].encode()),
        "root_path": "",
        "query_string": case.get("query", b""),
        "headers": headers,
        "client": ("127.0.0.1", 50000),
        "server": ("gateway.test", 80),
    }
    if "raw_names" in case:
        scope["apim.raw_header_names"] = case["raw_names"]
    return scope


async def _run_case(application: Any, case: dict[str, Any]) -> dict[str, Any]:
    body = case.get("body", b"")
    scope = _case_scope(case, body)
    chunks = [body[: len(body) // 2], body[len(body) // 2 :]] if len(body) > 1024 else [body]
    incoming = [
        {"type": "http.request", "body": chunk, "more_body": index < len(chunks) - 1}
        for index, chunk in enumerate(chunks)
    ]
    sent: list[dict[str, Any]] = []
    done = asyncio.Event()

    async def receive() -> dict[str, Any]:
        if incoming:
            return incoming.pop(0)
        await done.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)
        if message["type"] == "http.response.body" and not message.get("more_body", False):
            done.set()

    await application(scope, receive, send)
    done.set()
    start = next(message for message in sent if message["type"] == "http.response.start")
    reply = b"".join(message.get("body", b"") for message in sent if message["type"] == "http.response.body")
    return {
        "status": start["status"],
        "headers": [[name, value] for name, value in start.get("headers", [])],
        "body_sha256": hashlib.sha256(reply).hexdigest(),
        "body_length": len(reply),
    }


async def _collect() -> dict[str, Any]:
    import httpx

    from app.config import GatewayConfig, RouteConfig
    from app.main import create_app

    output: dict[str, Any] = {}
    for config_name, overrides in _configs().items():
        seen: list[dict[str, Any]] = []
        routes = [
            RouteConfig(name="plain", path_prefix="/api", upstream_base_url="http://backend.test"),
            RouteConfig(
                name="policy", path_prefix="/policy", upstream_base_url="http://backend.test/base", policies_xml=_POLICY
            ),
        ]
        cfg = GatewayConfig(allow_anonymous=True, routes=routes, **overrides)
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda r, seen=seen: _backend_reply(r, seen))
        ) as backend:
            application = create_app(config=cfg, http_client=backend)
            async with application.router.lifespan_context(application):
                for case in _cases():
                    before = len(seen)
                    reply = await _run_case(application, case)
                    store = application.state.monitoring_store
                    record = dict(store.requests[-1]) if store.requests else {}
                    record.pop("timestamp", None)
                    record.pop("time", None)
                    record.pop("duration_ms", None)
                    output[f"{config_name}/{case['name']}"] = {
                        "backend": seen[before:],
                        "reply": reply,
                        "monitoring": record,
                    }
    return _mask(output)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--app-root", help="Load the app package from this source tree")
    args = parser.parse_args()
    if args.app_root:
        root = str(Path(args.app_root).resolve())
        sys.path.insert(0, root)
        import app as app_package

        assert str(Path(app_package.__file__).resolve()).startswith(root), app_package.__file__
    logging.disable(logging.CRITICAL)
    try:
        result = asyncio.run(_collect())
    finally:
        # A test calls main() in-process: left disabled, every later test that reads a log line sees none.
        logging.disable(logging.NOTSET)
    args.output.write_text(json.dumps(result, indent=1, sort_keys=True) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
