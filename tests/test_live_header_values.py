"""What a live gateway made of header values from expressions (recorded 2026-12-17 and 2026-12-18)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote_plus

import httpx
import pytest
from fastapi import HTTPException
from node_ids import plain

from app.config import GatewayConfig
from app.main import create_app
from app.policy import parse_policies_xml

FIXTURES = Path(__file__).parent / "fixtures"
RECORDED = json.loads((FIXTURES / "azure_header_values_2026-12-17.json").read_text())
# Characters outside Latin-1 and values of whitespace alone.
CHARACTERS = json.loads((FIXTURES / "azure_header_characters_2026-12-18.json").read_text())["expressions"]
VALUE = '@(System.Net.WebUtility.UrlDecode(context.Request.Url.Query.GetValueOrDefault("v","none")))'
SET = f'<set-header name="x-v" exists-action="override"><value>{VALUE}</value></set-header>'
SEEN = '@(System.Net.WebUtility.UrlEncode(context.Request.Headers["x-v"][0]))'
OK = '<set-status code="200" reason="OK" />'
INBOUND = {
    "to the backend": SET,
    "to the caller": f"<return-response>{OK}{SET}<set-body>ok</set-body></return-response>",
    "to a policy": f"{SET}<return-response>{OK}<set-body>{SEEN}</set-body></return-response>",
}
ON_ERROR = (
    '<set-header name="x-le" exists-action="override"><value>@(context.LastError.Source + "|" + '
    'context.LastError.Reason + "|" + System.Net.WebUtility.UrlEncode(context.LastError.Message) + "|" + '
    'context.LastError.Section + "|" + context.LastError.Scope)</value></set-header>'
)


def _get(inbound: str, sent: list[httpx.Request], url: str, *lines: tuple[bytes, bytes]) -> httpx.Response:
    def backend(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, text="echoed")

    policies = (
        f"<policies><inbound>{inbound}</inbound><backend><base /></backend><outbound><base /></outbound>"
        f"<on-error>{ON_ERROR}</on-error></policies>"
    )
    api = {
        "name": "h",
        "path": "h",
        "subscription_required": False,
        "upstream_base_url": "http://backend.example",
        "policies_xml": policies,
        "operations": {"get": {"name": "get", "method": "GET", "url_template": "/x"}},
    }
    config = GatewayConfig.model_validate({"allow_anonymous": True, "apis": {"h": api}})
    app = create_app(config=config, http_client=httpx.AsyncClient(transport=httpx.MockTransport(backend)))

    async def call() -> httpx.Response:
        # Starlette's test client reads and writes headers as UTF-8; this transport leaves the bytes alone.
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=True)
        async with app.router.lifespan_context(app), httpx.AsyncClient(transport=transport) as client:
            return await client.get(f"http://localhost{url}", headers=list(lines))

    return asyncio.run(call())


@pytest.mark.parametrize(
    "case", RECORDED["expressions"] + CHARACTERS, ids=lambda case: f"{case['where']} {plain(case['value'])}"
)
def test_a_header_value_is_sent_or_refused_as_azure_did(case: dict[str, Any]) -> None:
    sent: list[httpx.Request] = []
    reply = _get(INBOUND[case["where"]], sent, f"/h/x?v={quote(case['value'])}")
    refusal = reply.headers.get("x-le")
    assert reply.status_code == case["status"]
    assert (unquote_plus(refusal) if refusal else None) == case.get("last error")
    if "sent" in case:
        # The recording's backend dropped spaces and tabs before a value, not after it.
        assert dict(sent[0].headers.raw)[b"x-v"].decode("latin-1").lstrip(" \t") == case["sent"]
    if case["where"] == "to the caller" and case["status"] == 200:
        answered = dict(reply.headers.raw).get(b"x-v")
        assert (answered.decode("latin-1") if answered is not None else None) == case["answered"]
    if "seen" in case:
        # The policy saw UTF-16 units, so a character outside the Basic Multilingual Plane is two.
        units = memoryview(unquote_plus(reply.text).encode("utf-16-le", "surrogatepass")).cast("H").tolist()
        assert units == [int(code) for code in case["seen"].split(",")]


@pytest.mark.parametrize("case", RECORDED["literals"], ids=lambda case: plain(case["xml"]))
def test_a_value_written_in_the_policy(case: dict[str, Any]) -> None:
    sent: list[httpx.Request] = []
    written = f'<set-header name="x-v" exists-action="override"><value>{case["xml"]}</value></set-header>'
    if "refused" in case:
        policies = f"<policies><inbound>{written}</inbound></policies>"
        with pytest.raises(HTTPException, match=case["refused"]):
            parse_policies_xml(policies)
        return
    assert _get(written, sent, "/h/x").status_code == 200
    assert dict(sent[0].headers.raw)[b"x-v"].decode("latin-1") == case["sent"]


def test_a_header_the_caller_sent_outside_ascii_reaches_the_backend() -> None:
    sent: list[httpx.Request] = []
    assert _get("", sent, "/h/x", (b"x-v", b"\xe9")).status_code == 200
    assert dict(sent[0].headers.raw)[b"x-v"] == b"\xe9"


READ_BACK = json.loads((FIXTURES / "azure_header_characters_2026-12-18.json").read_text())["read back"]
LIST = (
    '@(context.Request.Headers.ContainsKey("x-v") ? context.Request.Headers["x-v"].Length.ToString() + "|" + '
    'string.Join("|", context.Request.Headers["x-v"].Select(x => System.Net.WebUtility.UrlEncode("[" + x + "]")))'
    ' + "|" + System.Net.WebUtility.UrlEncode("[" + context.Request.Headers.GetValueOrDefault("x-v","none") + "]")'
    ' : "absent")'
)


@pytest.mark.parametrize("case", READ_BACK, ids=lambda case: f"{case['where']} {plain(case['value'])}")
def test_a_header_value_reads_back_as_azure_showed_it(case: dict[str, Any]) -> None:
    returned = f"<return-response>{OK}<set-body>{LIST}</set-body></return-response>"
    if case["where"] == "set by a policy":
        reply = _get(SET + returned, [], f"/h/x?v={quote(case['value'])}")
    else:
        reply = _get(returned, [], "/h/x", (b"x-v", case["value"].encode("latin-1")))
    assert reply.status_code == case["status"]
    if "last error" in case:
        assert unquote_plus(reply.headers["x-le"]) == case["last error"]
        return
    count, *items, joined = reply.text.split("|")
    assert {
        "count": int(count),
        "items": [unquote_plus(item)[1:-1] for item in items],
        "GetValueOrDefault": unquote_plus(joined)[1:-1],
    } == case["seen"]
