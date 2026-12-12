"""Policy expressions, as a live APIM evaluated them on 2026-12-11.

`fixtures/azure_expressions_2026-12-11.json` holds the API policy, each
operation's policy and the calls made to it: the request and the live reply.
Each call runs against a fresh gateway whose backend echoes the request, at the
time the live call was answered.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import GatewayConfig
from app.main import create_app

CAPTURE = json.loads((Path(__file__).parent / "fixtures" / "azure_expressions_2026-12-11.json").read_text())
# Headers that depend on the transport rather than the policy.
_TRANSPORT_HEADERS = {"date", "content-length", "connection", "transfer-encoding"}
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def _backend(request: httpx.Request) -> httpx.Response:
    echo = {
        "method": request.method,
        "target": request.url.raw_path.decode(),
        "headers": dict(request.headers),
        "body": request.content.decode("utf-8", "replace"),
    }
    return httpx.Response(200, json=echo)


def _gateway() -> TestClient:
    api = CAPTURE["api"]
    config = GatewayConfig.model_validate(
        {
            "allow_anonymous": True,
            "apis": {
                api["path"]: {
                    "name": api["path"],
                    "path": api["path"],
                    "upstream_base_url": api["serviceUrl"],
                    "subscription_required": False,
                    "policies_xml": CAPTURE["api_policy"],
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
    client = TestClient(
        create_app(config=config, http_client=httpx.AsyncClient(transport=httpx.MockTransport(_backend))),
        base_url="https://apim-example.azure-api.net",
        client=("192.0.2.10", 50000),
        follow_redirects=False,
    )
    for name in ("accept", "accept-encoding", "connection", "user-agent"):
        client.headers.pop(name, None)
    return client


def _steady(text: str) -> object:
    """Generated IDs are not compared; a reply that echoes the backend request is the backend's, not the policy's."""
    text = _UUID.sub("<id>", text)
    try:
        value = json.loads(text)
    except ValueError:
        return text
    if isinstance(value, dict) and {"method", "target", "headers"} <= set(value):
        return "<echo>"
    return value if isinstance(value, dict) and "Source" in value else text


def _headers(pairs) -> list[list[str]]:
    return sorted(
        [name.lower(), _UUID.sub("<id>", value)] for name, value in pairs if name.lower() not in _TRANSPORT_HEADERS
    )


@pytest.mark.parametrize(
    "call", CAPTURE["calls"], ids=[f"{call['operation']}-{call['label']}" for call in CAPTURE["calls"]]
)
def test_an_expression_answers_as_a_live_apim_answered(call: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    answered_at = call["at"] + call["took"]
    monkeypatch.setattr(time, "time", lambda: answered_at)
    with _gateway() as client:
        got = client.request(
            call["method"],
            call["url"],
            headers=[tuple(pair) for pair in call["headers"]],
            content=call["body"].encode("latin1") or None,
        )
    assert got.status_code == call["status"]
    assert _headers(got.headers.multi_items()) == _headers(call["reply_headers"])
    assert _steady(got.content.decode("latin1")) == _steady(call["reply"])
