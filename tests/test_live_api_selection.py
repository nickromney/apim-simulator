"""How a live APIM picked an API, a revision and a key, and what it answered when it refused one.

Recorded on 2026-12-16 in `azure_api_selection_2026-12-16.json`. Keys and activity IDs are
placeholders. The reason phrase is kept for reference: an ASGI server cannot send its own.
"""

from __future__ import annotations

import json
import re
from functools import cache
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import GatewayConfig
from app.main import create_app

AZURE = json.loads((Path(__file__).parent / "fixtures" / "azure_api_selection_2026-12-16.json").read_text())
SCHEMA = "type Query { pet: Pet bare: String byId(id: ID!): Pet }\ntype Pet { id: ID! name: String }\n"
COMPARED = {"x-api", "x-le", "x-gen", "x-out", "www-authenticate"}
LAST_ERROR = '@(string.Join("|", new [] { context.LastError.Source, context.LastError.Reason, context.LastError.Message, context.LastError.Section, context.LastError.Scope }))'


def _set(name: str, value: str) -> str:
    return f'<set-header name="{name}" exists-action="override"><value>{value}</value></set-header>'


def _policies(inbound: str, generation: str = "1", outbound: str = "") -> str:
    on_error = _set("x-le", LAST_ERROR.replace('"', "&quot;")) + _set("x-gen", generation)
    return (
        f"<policies><inbound><base />{inbound}</inbound><backend><base /></backend>"
        f"<outbound><base />{outbound}</outbound><on-error><base />{on_error}</on-error></policies>"
    )


def _answer(text: str) -> str:
    return (
        f'<return-response><set-status code="200" reason="OK" />{_set("x-api", text)}'
        f"<set-body>{text}</set-body></return-response>"
    )


def _cors(method: str = "GET", extra: str = "") -> str:
    return (
        f"<cors{extra}><allowed-origins><origin>https://allowed.example.test</origin></allowed-origins>"
        f"<allowed-methods><method>{method}</method></allowed-methods></cors>"
    )


CHECK = (
    '<check-header name="x-need" failed-check-httpcode="403" failed-check-error-message="need it" ignore-case="true" />'
)
CORS_CASES = {
    "answer-then-cors": _answer("early") + _cors(),
    "cors-then-answer": _cors() + _answer("late"),
    "refuse-then-cors": CHECK + _cors() + _answer("late"),
    "answer-then-lenient": _answer("early") + _cors(extra=' terminate-unmatched-request="false"'),
}


def _api(name: str, path: str, policies: str | None = None, **more: Any) -> dict[str, Any]:
    return {
        "name": name,
        "path": path,
        "upstream_base_url": "",
        "protocols": ["https"],
        "subscription_required": False,
        "operations": {"get": {"name": "get", "method": "GET", "url_template": "/x"}},
        "policies_xml": policies or _policies(_answer(name)),
        **more,
    }


def _apis() -> dict[str, dict[str, Any]]:
    second = _api("r", "demo-r", _policies(_answer("rev2")))
    first = _api("r", "demo-r", _policies(_answer("rev1")))
    revisions = {
        number: {"revision": number, "is_current": number == "1", "is_online": True, "definition": definition}
        for number, definition in (("1", first), ("2", second))
    }
    versions = {
        f"{scheme}-{version}": _api(
            f"{scheme}-{version}", f"demo-{scheme}", api_version_set=scheme, api_version=version
        )
        for scheme in "hqs"
        for version in ("v1", "v2")
    }
    return {
        "a": _api("a", "demo-a", subscription_required=True),
        "b": _api("b", "demo-b", subscription_required=True, products=["p"]),
        "secure": _api("secure", "demo-secure"),
        "both": _api("both", "demo-both", protocols=["http", "https"]),
        "plain": _api("plain", "demo-plain", protocols=["http"]),
        "hn": _api("hn", "demo-hn", operations={}, api_version_set="h", api_version="v1"),
        "r": {**first, "revision": "1", "revisions": revisions},
        "g": _graphql(_policies("")),
        **versions,
    }


def _graphql(policies: str, service_url: str = "") -> dict[str, Any]:
    operations = {"graphql": {"name": "GraphQL", "method": "POST", "url_template": "/"}}
    graphql = {"schema_document": SCHEMA}
    return _api("g", "demo-g", policies, upstream_base_url=service_url, operations=operations, graphql=graphql)


def _changed_api(area: str, label: str) -> dict[str, dict[str, Any]]:
    """The API whose policies or service URL the recording changed for this call."""
    case = label.split(",")[0]
    if area == "cors":
        return {"a": _api("a", "demo-a", _policies(CORS_CASES[case], case), subscription_required=True)}
    if area != "graphql-policies":
        return {}
    early = "context.Request.Headers.ContainsKey(&quot;x-early&quot;)"
    inbound = f'<choose><when condition="@({early})">{_answer("early")}</when></choose>'
    generation = "3" if case == "url" else "2" if label.endswith("cors") else "1"
    if generation == "2":
        inbound += _cors("POST")
    service_url = "https://192.0.2.10/demo-src/x" if case == "url" else ""
    return {"g": _graphql(_policies(inbound, generation, _set("x-out", "ran")), service_url)}


def _config(area: str, label: str) -> GatewayConfig:
    scopes: dict[str, dict[str, Any]] = {
        "a": {"api_id": "a"},
        "b": {"api_id": "b"},
        "product": {"products": ["p"]},
        "all": {"all_apis": True},
        **{state: {"api_id": "a", "state": state} for state in ("suspended", "cancelled", "expired")},
    }
    subscriptions = {
        name: {"id": name, "name": name, "keys": {"primary": f"key-{name}", "secondary": f"other-{name}"}, **scope}
        for name, scope in scopes.items()
    }
    version_sets = {
        "h": {"display_name": "h", "versioning_scheme": "Header", "version_header_name": "x-ver"},
        "q": {"display_name": "q", "versioning_scheme": "Query", "version_query_name": "ver"},
        "s": {"display_name": "s", "versioning_scheme": "Segment"},
    }
    return GatewayConfig.model_validate(
        {
            "allow_anonymous": True,
            "products": {"p": {"name": "p"}},
            "apis": {**_apis(), **_changed_api(area, label)},
            "subscription": {"subscriptions": subscriptions},
            "api_version_sets": version_sets,
        }
    )


def _unreachable(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("refused", request=request)


@cache
def _app(area: str, label: str) -> Any:
    client = httpx.AsyncClient(transport=httpx.MockTransport(_unreachable))
    return create_app(config=_config(area, label), http_client=client)


def _send(call: dict[str, Any]) -> httpx.Response:
    varies = call["area"] in {"cors", "graphql-policies"}
    with TestClient(_app(call["area"] if varies else "", call["label"] if varies else "")) as client:
        return client.request(
            call.get("method", "GET"),
            f"{call.get('scheme', 'https')}://apim-example.azure-api.net{call['path']}",
            headers=call["headers"],
            content=call.get("body"),
        )


def _compared(headers: Any) -> dict[str, str]:
    kept = {k: v for k, v in headers.items() if k in COMPARED or k.startswith("access-control-")}
    if "BackendConnectionFailure" in kept.get("x-le", ""):  # the message names the address and the socket error
        kept["x-le"] = "|".join(kept["x-le"].split("|")[:2])
    return kept


@pytest.mark.parametrize("call", AZURE["calls"], ids=lambda call: f"{call['area']}: {call['label']}")
def test_a_call_is_answered_as_recorded(call: dict[str, Any]) -> None:
    reply = _send(call)
    body = re.sub(r'("activityId": ?")[^"]+', r"\1<id>", reply.text)
    assert (reply.status_code, body) == (call["status"], call["reply_body"])
    assert _compared(reply.headers) == _compared(call["reply_headers"])
