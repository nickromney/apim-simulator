"""The wait policy runs its children at the same time.

Recorded behaviour, including where a live gateway differs from Microsoft's page,
is in tests/test_live_apim_wait.py and docs/WAIT-POLICY.md.
"""

from __future__ import annotations

import asyncio
import time

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.config import GatewayConfig, RouteConfig
from app.main import create_app
from app.policy import parse_policies_xml

# How long the slow callout waits to see the fast one start; the gateway runs both at once only if it does.
PATIENCE = 2.0


def _send(name: str) -> str:
    return (
        f'<send-request mode="new" response-variable-name="{name}" timeout="5" ignore-error="false">'
        f"<set-url>http://callout.test/{name}</set-url><set-method>GET</set-method></send-request>"
    )


def _policy(wait_for: str) -> str:
    return (
        "<policies><inbound><base />"
        f'<wait for="{wait_for}">{_send("slow")}{_send("fast")}</wait>'
        '<set-header name="X-Got" exists-action="override"><value>'
        '@((context.Variables.ContainsKey("fast") ? "fast" : "") + "," + (context.Variables.ContainsKey("slow") ? "slow" : ""))'
        "</value></set-header></inbound><backend><base /></backend><outbound><base /></outbound>"
        "<on-error><base /></on-error></policies>"
    )


def _gateway(policy: str, seen: list[str], overlapped: list[bool]) -> TestClient:
    fast_started = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        name = request.url.path.strip("/")
        if request.url.host == "callout.test":
            if name == "fast":
                fast_started.set()
                return httpx.Response(200, text=name)
            try:
                await asyncio.wait_for(fast_started.wait(), PATIENCE)
                overlapped.append(True)
            except TimeoutError:
                overlapped.append(False)
            await asyncio.sleep(PATIENCE)
            return httpx.Response(200, text=name)
        seen.append(request.headers.get("x-got", ""))
        return httpx.Response(200)

    config = GatewayConfig(
        allow_anonymous=True,
        routes=[
            RouteConfig(name="r", path_prefix="/api", upstream_base_url="http://backend.test", policies_xml=policy)
        ],
    )
    return TestClient(create_app(config=config, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler))))


def test_wait_for_all_runs_the_children_together_and_waits_for_each() -> None:
    seen: list[str] = []
    overlapped: list[bool] = []
    with _gateway(_policy("all"), seen, overlapped) as client:
        client.get("/api/x")

    assert overlapped == [True]
    assert seen == ["fast,slow"]


def test_wait_for_any_goes_on_when_the_first_child_finishes() -> None:
    seen: list[str] = []
    overlapped: list[bool] = []
    with _gateway(_policy("any"), seen, overlapped) as client:
        started = time.monotonic()
        client.get("/api/x")
        took = time.monotonic() - started

    assert seen == ["fast,"]
    assert took < PATIENCE


def test_wait_holds_only_the_children_a_live_gateway_accepts() -> None:
    xml = '<policies><inbound><wait for="all"><set-header name="X" exists-action="override"><value>1</value></set-header></wait></inbound></policies>'
    with pytest.raises(HTTPException) as refused:
        parse_policies_xml(xml)
    assert "invalid child element 'set-header'" in str(refused.value.detail)


def test_wait_for_must_be_all_or_any() -> None:
    with pytest.raises(HTTPException) as refused:
        parse_policies_xml(f'<policies><inbound><wait for="some">{_send("fast")}</wait></inbound></policies>')
    assert "'some' is not within allowed values range" in str(refused.value.detail)


def test_wait_for_is_required_though_the_docs_give_it_a_default() -> None:
    with pytest.raises(HTTPException) as refused:
        parse_policies_xml(f"<policies><inbound><wait>{_send('fast')}</wait></inbound></policies>")
    assert str(refused.value.detail) == "Error in element 'wait': The required attribute 'for' is missing."
