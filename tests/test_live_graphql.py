"""What a live APIM answered for a GraphQL API whose fields have HTTP resolvers.

Recorded on 2026-12-17 in `azure_graphql_2026-12-17.json`. Replies are compared byte for byte,
with activity IDs as placeholders, and so is every request a resolver sent to its backend.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import GatewayConfig
from app.graphql_errors import reply_json
from app.main import create_app

AZURE = json.loads((Path(__file__).parent / "fixtures" / "azure_graphql_2026-12-17.json").read_text())
CALLS = AZURE["calls"]
BACKEND = "http://192.0.2.10:18080"
LAST_ERROR = '@(context.LastError.Source + "|" + context.LastError.Reason + "|" + context.LastError.Message + "|" + context.LastError.Section + "|" + context.LastError.Scope)'
REPLIES: dict[str, tuple[int, Any]] = {
    "/pet": (200, {"id": "1", "name": "Rex"}),
    "/pets": (200, [{"id": "1", "name": "Rex"}, {"id": "2", "name": "Ada"}]),
    "/word": (200, "hello"),
    "/number": (200, 42),
    "/fail": (500, {"error": "boom"}),
    "/must": (500, {"error": "boom"}),
    "/none": (404, {"error": "none"}),
    "/list": (200, [1, 2]),
    "/noid": (200, {"name": "NoId"}),
    "/add": (200, {"id": "3", "name": "Added"}),
}


def _set(name: str, value: str) -> str:
    return f'<set-header name="{name}" exists-action="override"><value>{value}</value></set-header>'


def _resolver(
    field: str, url: str, *, type_name: str = "Query", method: str = "GET", request: str = "", response: str = ""
) -> dict[str, Any]:
    return {
        "name": field,
        "type_name": type_name,
        "field_name": field,
        "policies_xml": (
            f"<http-data-source><http-request><set-method>{method}</set-method><set-url>{url}</set-url>{request}"
            f"</http-request>{response}</http-data-source>"
        ),
    }


def _resolvers() -> list[dict[str, Any]]:
    plain = ("pet", "pets", "word", "number", "fail", "none", "text", "must")
    whole_body = "<set-body>@(context.Request.Body.As<JObject>(true).ToString())</set-body>"
    shaped = '<http-response><set-body>{"id":"9","name":"shaped"}</set-body></http-response>'
    return [
        *(_resolver(field, f"{BACKEND}/{field}") for field in plain),
        _resolver("wrongShape", f"{BACKEND}/list"),
        _resolver("missingId", f"{BACKEND}/noid"),
        _resolver("dead", "http://192.0.2.10:1/"),
        _resolver("byId", f'@($"{BACKEND}/pet/{{context.GraphQL.Arguments["id"]}}")'),
        _resolver("owner", f'@($"{BACKEND}/owner/{{context.GraphQL.Parent["id"]}}")', type_name="Pet"),
        _resolver(
            "add",
            f"{BACKEND}/add",
            type_name="Mutation",
            method="POST",
            request=_set("Content-Type", "application/json") + whole_body,
        ),
        _resolver("shaped", f"{BACKEND}/pet", response=shaped),
        _resolver("thrown", f"{BACKEND}/pet", request=_set("x-t", "@(((string)null).Length.ToString())")),
    ]


def _config() -> GatewayConfig:
    policies = (
        f"<policies><inbound><base />{_set('x-api-in', '1')}</inbound><backend><base /></backend>"
        f"<outbound><base /></outbound><on-error><base />{_set('x-le', LAST_ERROR)}</on-error></policies>"
    )
    api = {
        "name": "g",
        "path": "demo-g",
        "upstream_base_url": "",
        "subscription_required": False,
        "operations": {"graphql": {"name": "GraphQL", "method": "POST", "url_template": "/"}},
        "graphql": {
            "schema_document": AZURE["schema"],
            "resolvers": {resolver["name"]: resolver for resolver in _resolvers()},
        },
        "policies_xml": policies,
    }
    return GatewayConfig.model_validate({"allow_anonymous": True, "apis": {"g": api}})


def _without_ids(body: str) -> str:
    return re.sub(r'"activityId": "[^"]+"', '"activityId": "<id>"', body)


def _replay(call: dict[str, Any]) -> dict[str, Any]:
    sent: list[httpx.Request] = []

    def backend(request: httpx.Request) -> httpx.Response:
        if request.url.port == 1:
            raise httpx.ConnectError("refused", request=request)
        sent.append(request)
        if request.url.path == "/text":
            return httpx.Response(200, text="not json", headers={"content-type": "application/json"})
        last = request.url.path.rsplit("/", 1)[-1]
        status, body = REPLIES.get(request.url.path, (200, {"id": last, "name": f"N{last}"}))
        return httpx.Response(status, json=body)

    app = create_app(config=_config(), http_client=httpx.AsyncClient(transport=httpx.MockTransport(backend)))
    with TestClient(app, base_url="https://apim-example.azure-api.net", raise_server_exceptions=False) as client:
        reply = client.request(
            call.get("method", "GET"), call["path"], headers=call["headers"], content=call.get("body")
        )
    return {
        "status": reply.status_code,
        "type": reply.headers.get("content-type"),
        "body": _without_ids(reply.text),
        "last error": reply.headers.get("x-le"),
        "backend": sorted((request.method, request.url.path, request.content.decode()) for request in sent),
        "caller headers": sorted(_caller_headers(request.headers) for request in sent),
    }


def _caller_headers(headers: Any) -> list[tuple[str, str]]:
    lowered = {name.lower(): value for name, value in headers.items()}
    return [(name, lowered[name]) for name in ("authorization", "x-api-in", "x-caller") if name in lowered]


@pytest.mark.parametrize("call", CALLS, ids=lambda call: call["label"])
def test_a_graphql_call_is_answered_as_azure_answered_it(call: dict[str, Any]) -> None:
    azure = call["reply"]
    assert _replay(call) == {
        "status": azure["status"],
        "type": azure["headers"].get("content-type"),
        "body": _without_ids(azure["body"]),
        "last error": azure["headers"].get("x-le"),
        "backend": sorted((hit["method"], hit["path"], hit["body"]) for hit in azure["hits"]),
        "caller headers": sorted(_caller_headers(hit["headers"]) for hit in azure["hits"]),
    }


def _ask(query: str, **more: Any) -> dict[str, Any]:
    call = {
        "method": "POST",
        "path": "/demo-g",
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps({"query": query, **more}),
    }
    return _replay(call)


def test_errors_azure_was_not_seen_to_make_keep_the_parsers_wording() -> None:
    """These follow the recorded ones; Azure's words for them are not known."""
    reply = _ask("{pet{...F}} fragment F on Nope{name}")
    assert reply["status"] == 200
    assert json.loads(reply["body"]) == {
        "errors": [{"message": "Unknown type 'Nope'. Contact the api owner for more details."}]
    }


def test_a_failed_resolver_does_not_tell_the_caller_where_its_backend_is() -> None:
    for field in ("dead", "fail", "none", "text"):
        assert "192.0.2.10" not in _ask(f"{{{field}{{id}}}}")["body"]


@pytest.mark.parametrize(
    "value", ['quote " and \\ and \\" both', "\\u0041 stays text", "tab\tnewline\n", "<b>&'+`</b>", "é £ 😀", "\x7f"]
)
def test_an_escaped_reply_still_reads_back_as_the_same_text(value: str) -> None:
    written = reply_json({"data": {"word": value}})
    assert json.loads(written) == {"data": {"word": value}}
    assert written.isascii()
