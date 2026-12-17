"""What a live gateway made of header values from expressions (recorded 2026-12-17)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote_plus

import httpx
import pytest
from fastapi import HTTPException

from app.config import GatewayConfig
from app.main import create_app
from app.policy import parse_policies_xml

RECORDED = json.loads((Path(__file__).parent / "fixtures" / "azure_header_values_2026-12-17.json").read_text())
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


@pytest.mark.parametrize("case", RECORDED["expressions"], ids=lambda case: f"{case['where']} {case['value']!a}")
def test_a_header_value_is_sent_or_refused_as_azure_did(case: dict[str, Any]) -> None:
    sent: list[httpx.Request] = []
    reply = _get(INBOUND[case["where"]], sent, f"/h/x?v={quote(case['value'])}")
    refusal = reply.headers.get("x-le")
    assert reply.status_code == case["status"]
    assert (unquote_plus(refusal) if refusal else None) == case.get("last error")
    if "sent" in case:
        assert dict(sent[0].headers.raw)[b"x-v"].decode("latin-1").strip() == case["sent"]
    if case["where"] == "to the caller" and case["status"] == 200:
        assert dict(reply.headers.raw)[b"x-v"].decode("latin-1") == case["answered"]
    if "seen" in case:
        assert [ord(character) for character in unquote_plus(reply.text)] == [
            int(code) for code in case["seen"].split(",")
        ]


@pytest.mark.parametrize("case", RECORDED["literals"], ids=lambda case: ascii(case["xml"]))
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
