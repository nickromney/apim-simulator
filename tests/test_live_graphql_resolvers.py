"""What a live APIM made of GraphQL queries, variables, backend replies and schemas, case by case.

Recorded on 2026-12-17 in `azure_graphql_resolvers_2026-12-17.json`. Replies are compared byte for
byte, with activity IDs as placeholders, and so is every request a resolver sent to its backend.
"""

from __future__ import annotations

import base64
import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import unquote_plus

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from management_auth import OPERATOR
from node_ids import plain

from app.config import GatewayConfig
from app.graphql_data_source import resolver_policy
from app.graphql_resolver_policy import resolver_root
from app.http_protocol import RAW_HEADER_NAMES
from app.main import create_app

AZURE = json.loads((Path(__file__).parent / "fixtures" / "azure_graphql_resolvers_2026-12-17.json").read_text())
# Written as the recording wrote it: the message can hold characters no header can.
LAST_ERROR = (
    'context.LastError.Source + "|" + context.LastError.Reason + "|" + '
    'System.Net.WebUtility.UrlEncode(context.LastError.Message) + "|" + '
    'context.LastError.Section + "|" + context.LastError.Scope'
)
GUID = re.compile(r"\b[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}\b")
PET = '{"id": "1", "name": "Rex"}'
# Replies the backend had short names for.
SHORT = {"@P@": PET, "@PT@": f"{PET} tail", "L": f"[{PET}]"}


def _api(name: str, api: dict[str, Any]) -> dict[str, Any]:
    on_error = f'<set-header name="x-le" exists-action="override"><value>@({LAST_ERROR})</value></set-header>'
    return {
        "name": name,
        "path": f"demo-{name}",
        "upstream_base_url": "",
        "subscription_required": False,
        "operations": {"graphql": {"name": "GraphQL", "method": "POST", "url_template": "/"}},
        "graphql": {
            "schema_document": api["schema"],
            "resolvers": {
                key: {"name": key, "description": "d", "type_name": place, "field_name": field, "policies_xml": xml}
                for key, (place, field, xml) in api["resolvers"].items()
            },
        },
        "policies_xml": (
            f"<policies><inbound><base />{api['inbound']}</inbound><backend><base /></backend>"
            f"<outbound><base /></outbound><on-error><base />{on_error}</on-error></policies>"
        ),
    }


def _encoded(text: str) -> Any:
    return json.loads(base64.urlsafe_b64decode(text))


def _answer(path: str) -> tuple[int, str, str]:
    """The test backend that stood behind the live service."""
    kind, *rest = path.strip("/").split("/")
    if kind == "s":
        text, content_type = _encoded(rest[1])
        return int(rest[0]), SHORT.get(text, text), content_type
    if kind == "v":
        value = _encoded(rest[0])
    elif kind in AZURE["values"]:
        value = AZURE["values"][kind]
    elif kind == "by":
        value = {"id": rest[-1], "name": f"N{rest[-1]}"}
    else:
        value = "echoed" if kind == "echo" else {}
    return 200, json.dumps(value), "application/json"


class Gateway:
    """The recorded APIs on one simulator, and the requests its resolvers sent."""

    def __init__(self) -> None:
        self.sent: list[list[str]] = []
        config = GatewayConfig.model_validate(
            {
                "allow_anonymous": True,
                "control_plane": {"enabled": True},
                "apis": {name: _api(name, api) for name, api in AZURE["apis"].items()},
            }
        )
        transport = httpx.MockTransport(self._backend)
        app = create_app(config=config, http_client=httpx.AsyncClient(transport=transport))

        async def as_the_server(scope: Any, receive: Any, send: Any) -> None:
            # The server keeps the caller's spelling of a name; a test client lowers it.
            await app(scope | {RAW_HEADER_NAMES: [b"x-caller"]}, receive, send)

        self.client = TestClient(
            as_the_server, base_url="https://apim-example.azure-api.net", raise_server_exceptions=False
        )
        self.client.headers = {"accept": "*/*", "user-agent": "curl/8.7.1"}
        del self.client.headers["accept-encoding"], self.client.headers["connection"]

    def _backend(self, request: httpx.Request) -> httpx.Response:
        if request.url.port != 18080:
            raise httpx.ConnectError("refused", request=request)
        self.sent.append([request.method, request.url.raw_path.decode(), GUID.sub("<guid>", request.content.decode())])
        status, text, content_type = _answer(request.url.raw_path.decode())
        headers = {
            "Server": "test",
            "Date": "now",
            "Content-Type": content_type,
            "Content-Length": str(len(text.encode())),
        }
        sent = {name: value for name, value in headers.items() if value}
        return httpx.Response(status, stream=httpx.ByteStream(text.encode()), headers=sent)


@pytest.fixture(scope="module")
def gateway() -> Iterator[Gateway]:
    made = Gateway()
    with made.client:
        for name, api in AZURE["apis"].items():
            if "then" in api:
                _save_schema(made, name, api["then"])
        yield made


def _save_schema(gateway: Gateway, name: str, schema: str) -> None:
    reply = gateway.client.put(
        f"/apim/management/apis/{name}/graphql", json={"schema_document": schema}, headers=OPERATOR
    )
    assert reply.status_code == 200, reply.text


def _last_error(reply: httpx.Response) -> str | None:
    return unquote_plus(reply.headers["x-le"]) if "x-le" in reply.headers else None


def _id(call: dict[str, Any]) -> str:
    label = re.sub(r"[^ -~]", "?", call["label"])[:60]
    return f"{call['recording']}-{call['area']}-{plain(label)}"


@pytest.mark.parametrize("call", AZURE["calls"], ids=_id)
def test_a_graphql_call_is_answered_as_azure_answered_it(gateway: Gateway, call: dict[str, Any]) -> None:
    gateway.sent.clear()
    headers = call.get("headers", {"Content-Type": "application/json"})
    reply = gateway.client.post(
        f"/demo-{call['api']}" + (f"?{call['query']}" if "query" in call else ""),
        headers={name: value for name, value in headers.items() if value is not None},
        content=call["body"].encode("utf-8", "surrogatepass"),
    )
    assert {
        "status": reply.status_code,
        "type": reply.headers.get("content-type"),
        "reply": re.sub(r'"activityId": "[^"]+"', '"activityId": "<id>"', reply.text),
        "last error": _last_error(reply),
        "sent": sorted(gateway.sent),
    } == {
        "status": call["status"],
        "type": call.get("type", "application/json"),
        "reply": call["reply"],
        "last error": call.get("last error"),
        "sent": sorted(call["sent"]),
    }


# The service answered these three otherwise; docs/FIDELITY-CONTRACTS.md says why the simulator does not follow.
NOT_FOLLOWED = {"include-fragment in http-response", "publish-event in http-response", "bad expression"}
SAVES = [save for save in AZURE["saves"] if "xml" in save]


def _refusal(xml: str) -> str | None:
    try:
        resolver_root(xml)
        for section in ("inbound", "backend", "outbound"):
            resolver_policy(xml, section, GatewayConfig())
    except (ValueError, HTTPException) as exc:
        return str(getattr(exc, "detail", exc))
    return None


@pytest.mark.parametrize("save", SAVES, ids=lambda save: plain(save["label"]))
def test_a_resolver_policy_is_saved_or_refused_as_azure_did(save: dict[str, Any]) -> None:
    refused = _refusal(save["xml"])
    assert (refused is not None) == ((save["status"] >= 400) != (save["label"] in NOT_FOLLOWED))
    if refused and "'http-data-source' on line" in json.dumps(save.get("reply")):
        message = save["reply"]["error"]["details"][0]["message"].split(": ", 1)[1].replace("&quot;", '"')
        assert refused == f"Error in element 'http-data-source': {message}"
