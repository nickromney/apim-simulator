"""cache-lookup and cache-store, as a live APIM answered on 2026-12-11.

`fixtures/azure_cache_2026-12-11.json` holds each operation's policy, the calls
made to it in order with the reply the caller got and how many requests reached
the backend (none on a hit), and the policies Azure refused at save. The mock
backend below is the one those calls reached: `/counter` answers with the time,
so only a miss changes the body.

Not replayed: the two operations whose policies read `DateTime.UtcNow.Ticks`,
and the two calls whose backend claimed `Content-Encoding: gzip` for a plain body,
which the mock transport cannot send.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from urllib.parse import parse_qsl

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.config import ApiConfig, GatewayConfig, OperationConfig
from app.main import create_app
from app.management_service import placement_refusal
from app.policy import parse_policies_xml

CAPTURE = json.loads((Path(__file__).parent / "fixtures" / "azure_cache_2026-12-11.json").read_text())
BACKEND = "http://192.0.2.10:8080"
_NOT_COMPARED = {"date", "content-length", "connection", "transfer-encoding"}


def _backend(request: httpx.Request) -> httpx.Response:
    pairs = parse_qsl(request.url.query.decode(), keep_blank_values=True)
    query = dict(pairs)
    status, _, reason = query.get("status", "200 OK").partition(" ")
    sized = request.url.path.endswith("/size")
    content_type = "text/plain" if sized else "application/json"
    headers = [] if "noct" in query else [("content-type", content_type)]
    headers += [(name, value.strip()) for key, item in pairs if key == "rh" for name, _, value in [item.partition(":")]]
    body = b"x" * int(query.get("n", 0)) if sized else json.dumps({"served_at": time.time()}).encode()
    if int(status) in (204, 304) or request.method == "HEAD":
        body = b""
    return httpx.Response(int(status), content=body, headers=headers, extensions={"reason_phrase": reason.encode()})


class _Gateway:
    def __init__(self) -> None:
        self.seen: list[httpx.Request] = []

        def backend(request: httpx.Request) -> httpx.Response:
            self.seen.append(request)
            return _backend(request)

        path = CAPTURE["api_path"]
        config = GatewayConfig(
            allow_anonymous=True,
            apis={
                path: ApiConfig(
                    name=path,
                    path=path,
                    upstream_base_url=BACKEND,
                    subscription_required=False,
                    policies_xml=CAPTURE["api_policy"],
                    operations={
                        name: OperationConfig(
                            name=name, method=item["method"], url_template=item["template"], policies_xml=item["policy"]
                        )
                        for name, item in CAPTURE["operations"].items()
                    },
                )
            },
        )
        http = httpx.AsyncClient(transport=httpx.MockTransport(backend))
        self.client = TestClient(
            create_app(config=config, http_client=http),
            base_url="https://apim-example.azure-api.net",
            follow_redirects=False,
        )
        for name in ("accept", "accept-encoding", "connection", "user-agent"):
            self.client.headers.pop(name, None)


@pytest.fixture
def gateway():
    built = _Gateway()
    with built.client:
        yield built


def _differences(row: dict, got: httpx.Response, backend_requests: int) -> dict:
    ours = sorted(
        [name.lower(), value] for name, value in got.headers.multi_items() if name.lower() not in _NOT_COMPARED
    )
    found = {
        "status": got.status_code,
        "headers": ours,
        "backend requests": backend_requests,
        "reply": got.text if row["reply"] is not None else None,
    }
    expected = {
        "status": row["status"],
        "headers": row["reply_headers"],
        "backend requests": row["backend_requests"],
        "reply": row["reply"],
    }
    return {name: (expected[name], found[name]) for name in expected if expected[name] != found[name]}


@pytest.mark.parametrize("operation", list(CAPTURE["operations"]))
def test_a_cached_operation_answers_each_call_as_a_live_apim_did(
    gateway: _Gateway, operation: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hit or miss, the reply's caching headers, and a 304 from the entry, call by call.

    The clock is the moment the live gateway wrote its Date header for that call.
    """
    now = [0.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    differences = {}
    for number, row in enumerate(row for row in CAPTURE["calls"] if row["operation"] == operation):
        now[0] = row["clock"]
        gateway.seen.clear()
        gateway.client.cookies.clear()
        got = gateway.client.request(
            row["method"],
            row["url"],
            headers=[(name, value) for name, value in row["headers"]],
            content=row["body"].encode() or None,
        )
        found = _differences(row, got, len(gateway.seen))
        if found:
            differences[f"{number} {row['label']}"] = found
    assert differences == {}


_POSITION = re.compile(r" on line \d+, column \d+")


def _our_refusal(xml: str) -> str | None:
    refusal = placement_refusal(xml, "operation")
    if refusal is not None:
        return refusal
    try:
        parse_policies_xml(xml)
    except HTTPException as exc:
        return str(exc.detail)
    return None


@pytest.mark.parametrize("row", CAPTURE["refused"], ids=lambda row: row["operation"])
def test_a_cache_policy_is_refused_at_save_as_a_live_apim_refused_it(row: dict) -> None:
    """Azure's wording; the parser does not know the line and column, so only placement refusals carry them."""
    ours = _our_refusal(row["policy"])

    assert ours is not None
    assert _POSITION.sub("", ours) == _POSITION.sub("", row["message"])


@pytest.mark.parametrize(
    "lookup, store",
    [
        ('vary-by-developer="@(true)" vary-by-developer-groups="false"', 'duration="60"'),
        ('vary-by-developer="false" vary-by-developer-groups="false"', 'duration="@(60)"'),
        ('vary-by-developer="false" vary-by-developer-groups="false" must-revalidate="true"', 'duration="60"'),
        ('vary-by-developer="false" vary-by-developer-groups="false" caching-type="prefer-external"', 'duration="60"'),
    ],
)
def test_what_a_live_apim_saved_without_complaint(lookup: str, store: str) -> None:
    xml = (
        f"<policies><inbound><base /><cache-lookup {lookup}><vary-by-header>Authorization</vary-by-header>"
        "<vary-by-header>Authorization</vary-by-header><vary-by-query-parameter>a b</vary-by-query-parameter>"
        "</cache-lookup></inbound><backend><base /></backend>"
        f"<outbound><base /><cache-store {store} /><set-header name='X' exists-action='override'>"
        "<value>1</value></set-header></outbound><on-error><base /></on-error></policies>"
    )

    assert _our_refusal(xml) is None
