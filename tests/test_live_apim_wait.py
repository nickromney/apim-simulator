"""The wait policy, as a live APIM ran it on 2026-12-12.

`fixtures/azure_wait_2026-12-12.json` holds each operation's policy, the
policies a live service refused at save, and one call to each saved operation:
the reply, how long it took, and which requests the backend answered. The
backend waited `d` ms before answering and answered with the status in `st`.
A request the gateway abandoned, or never sent, is not in `answered`; a live
gateway sometimes sends a request it is about to abandon and sometimes does not.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path
from urllib.parse import parse_qsl

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.config import GatewayConfig
from app.main import create_app
from app.management_service import placement_refusal
from app.policy import parse_policies_xml

CAPTURE = json.loads((Path(__file__).parent / "fixtures" / "azure_wait_2026-12-12.json").read_text())
API_POLICY = (
    "<policies><inbound /><backend><forward-request /></backend><outbound /><on-error><set-body>"
    '@(new JObject(new JProperty("Source", context.LastError.Source), new JProperty("Reason", context.LastError.Reason), '
    'new JProperty("Message", context.LastError.Message), new JProperty("Section", context.LastError.Section), '
    'new JProperty("Status", context.Response.StatusCode)).ToString())'
    "</set-body></on-error></policies>"
)


def _backend(answered: list[str]):
    async def handler(request: httpx.Request) -> httpx.Response:
        query = dict(parse_qsl(request.url.query.decode()))
        name = query.get("v", "<forward>")
        if "d" in query:
            delay = int(query["d"]) / 1000
            read_timeout = (request.extensions.get("timeout") or {}).get("read")
            if read_timeout is not None and delay > read_timeout:
                await asyncio.sleep(read_timeout)
                raise httpx.ReadTimeout("timed out", request=request)
            await asyncio.sleep(delay)
        answered.append(name)
        status = int(query.get("st", "200_OK").split("_")[0])
        return httpx.Response(status, json={"method": request.method, "target": request.url.raw_path.decode()})

    return handler


def _gateway(answered: list[str]) -> TestClient:
    config = GatewayConfig.model_validate(
        {
            "allow_anonymous": True,
            "apis": {
                "sim-wait": {
                    "name": "sim-wait",
                    "path": "sim-wait",
                    "upstream_base_url": "http://192.0.2.10:8080",
                    "subscription_required": False,
                    "policies_xml": API_POLICY,
                    "operations": {
                        name: {
                            "name": name,
                            "method": operation["method"],
                            "url_template": operation["template"],
                            "policies_xml": operation["policy"],
                        }
                        for name, operation in CAPTURE["operations"].items()
                    },
                }
            },
        }
    )
    transport = httpx.MockTransport(_backend(answered))
    return TestClient(create_app(config=config, http_client=httpx.AsyncClient(transport=transport)))


def _reply(got: httpx.Response):
    try:
        value = got.json()
    except ValueError:
        return got.text
    if isinstance(value, dict) and {"method", "target"} <= set(value):
        return {"echo": value["target"]}
    return got.text


def _steady(reply):
    """The live error envelope is indented with CRLF; compare it as data."""
    if isinstance(reply, str):
        try:
            return json.loads(reply)
        except ValueError:
            return reply
    return reply


@pytest.mark.parametrize("call", CAPTURE["calls"], ids=[call["operation"] for call in CAPTURE["calls"]])
def test_a_wait_runs_as_on_a_live_apim(call: dict) -> None:
    answered: list[str] = []
    with _gateway(answered) as client:
        got = client.get(f"/sim-wait/{call['operation']}")

    assert got.status_code == call["status"]
    assert _steady(_reply(got)) == _steady(call["reply"])
    assert sorted(answered) == call["answered"]
    headers = {name.lower(): value for name, value in got.headers.items()}
    for name, value in call["reply_headers"]:
        assert headers.get(name.lower()) == value


def test_children_run_at_the_same_time() -> None:
    """Two children of 0.3 s and 1.5 s took 1.7 s on a live gateway, not 1.8 s plus overhead."""
    call = next(call for call in CAPTURE["calls"] if call["operation"] == "all_two")
    with _gateway([]) as client:
        started = time.monotonic()
        client.get("/sim-wait/all_two")
        took = time.monotonic() - started
    assert took < 1.5 + 0.3
    assert call["took"] < 1.5 + 0.3


_POSITION = re.compile(r" on line \d+, column \d+")


def _our_refusal(xml: str) -> str | None:
    """What a management save says: placement first, as tests/test_live_apim_cache.py checks it."""
    refusal = placement_refusal(xml, "operation")
    if refusal is not None:
        return refusal
    try:
        parse_policies_xml(xml)
    except HTTPException as exc:
        return str(exc.detail)
    return None


@pytest.mark.parametrize("refused", CAPTURE["refused"], ids=[row["operation"] for row in CAPTURE["refused"]])
def test_a_wait_is_refused_at_save_as_on_a_live_apim(refused: dict) -> None:
    """Azure's wording; the parser does not know the line and column, so only placement refusals carry them."""
    ours = _our_refusal(refused["policy"])

    assert ours is not None
    assert _POSITION.sub("", ours) == _POSITION.sub("", refused["message"])
