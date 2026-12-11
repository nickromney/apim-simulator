"""set-body Liquid templates and xsl-transform, as a live APIM ran them on 2026-12-11.

`fixtures/azure_liquid_xslt_2026-12-11.json` holds each operation's policy, the
calls made to it and, for a call that reached the backend, the body the backend
received. The recording's backend echoed the request, or answered with the body
given as `b64` and the type given as `ct` in the query.
"""

from __future__ import annotations

import base64
import json
import re
from pathlib import Path
from urllib.parse import parse_qsl

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.config import GatewayConfig
from app.main import create_app
from app.policy import parse_policies_xml

CAPTURE = json.loads((Path(__file__).parent / "fixtures" / "azure_liquid_xslt_2026-12-11.json").read_text())


def _backend(received: list[bytes]):
    def handler(request: httpx.Request) -> httpx.Response:
        received.append(request.content)
        query = dict(parse_qsl(request.url.query.decode(), keep_blank_values=True))
        if "b64" in query:
            body = base64.urlsafe_b64decode(query["b64"] + "=" * (-len(query["b64"]) % 4))
            return httpx.Response(200, content=body, headers={"content-type": query.get("ct", "text/plain")})
        echo = {"method": request.method, "body": request.content.decode("latin-1")}
        return httpx.Response(200, json=echo)

    return handler


def _gateway(received: list[bytes]) -> TestClient:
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
    transport = httpx.MockTransport(_backend(received))
    client = TestClient(
        create_app(config=config, http_client=httpx.AsyncClient(transport=transport)),
        base_url="https://apim-example.azure-api.net",
    )
    for name in ("accept", "accept-encoding", "connection", "user-agent"):
        client.headers.pop(name, None)
    return client


def _echoed(reply: str) -> bool:
    try:
        value = json.loads(reply)
    except ValueError:
        return False
    return isinstance(value, dict) and "method" in value


def _content_type(pairs) -> str | None:
    return next((value for name, value in pairs if name.lower() == "content-type"), None)


@pytest.mark.parametrize(
    "call", CAPTURE["calls"], ids=[f"{call['operation']}-{call['label']}" for call in CAPTURE["calls"]]
)
def test_a_call_answers_as_a_live_apim_answered(call: dict) -> None:
    received: list[bytes] = []
    with _gateway(received) as client:
        got = client.request(
            call["method"],
            call["url"],
            headers=[tuple(pair) for pair in call["headers"]],
            content=call["body"].encode("utf-8") or None,
        )

    assert got.status_code == call["status"]
    if call["backend_body"] is not None and call["method"] == "POST":
        # What the transform sent on: the live backend's view, read as latin-1.
        assert received[0].decode("latin-1") == call["backend_body"]
    if not _echoed(call["reply"]):
        assert got.content.decode("latin-1") == call["reply"]
        assert _content_type(got.headers.multi_items()) == _content_type(call["reply_headers"])


def _without_position(message: str) -> str:
    """The simulator does not report where in the policy document an element sits."""
    return re.sub(r"\s+", " ", re.sub(r" on line \d+, column \d+", "", message))


@pytest.mark.parametrize(
    "refused",
    [row for row in CAPTURE["refused"] if row["error"]["details"][0]["target"] != "representation"],
    ids=lambda row: row["operation"],
)
def test_a_policy_is_refused_at_save_as_a_live_apim_refused_it(refused: dict) -> None:
    with pytest.raises(HTTPException) as caught:
        parse_policies_xml(refused["policy"])
    assert _without_position(str(caught.value.detail)) == _without_position(refused["error"]["details"][0]["message"])


def test_a_malformed_stylesheet_is_refused_at_save() -> None:
    malformed = next(row for row in CAPTURE["refused"] if row["operation"] == "xsl_invalid")
    with pytest.raises(Exception):  # noqa: B017 - the XML parser's own error, as on a live service
        parse_policies_xml(malformed["policy"])
