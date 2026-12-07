"""Behaviour copied from a live APIM after the policy guide journeys were run against one.

Each test states what a Developer-tier service did on 2026-12-05 where the
simulator had done something else: it accepted a duplicate API name, invented
an owner for a subscription, accepted `cross-domain` below global scope,
accepted a member read off an uncast context variable, returned a saved policy
byte for byte, and answered listTrace in a shape of its own.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from management_auth import OPERATOR

from app.config import GatewayConfig
from app.control_plane import ControlPlaneConfig
from app.main import create_app
from app.policy_expr_types import object_member_error
from app.policy_format import format_policy_rawxml
from app.urls import http_url

TENANT = OPERATOR
ADMIN = "/apim/management"
FORMAT_CASES = json.loads(Path("tests/fixtures/azure_policy_format.json").read_text())
SECTIONS = "<backend><base /></backend><outbound><base /></outbound><on-error><base /></on-error>"


def _upstream(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"headers": dict(request.headers)})


@pytest.fixture
def client():
    config = GatewayConfig(allow_anonymous=True, control_plane=ControlPlaneConfig(enabled=True))
    app = create_app(config=config, http_client=httpx.AsyncClient(transport=httpx.MockTransport(_upstream)))
    with TestClient(app) as running:
        yield running


def _api(client: TestClient, api_id: str, **more: object) -> httpx.Response:
    body = {"name": api_id, "path": api_id, "upstream_base_url": http_url("upstream"), "subscription_required": False}
    return client.put(f"{ADMIN}/apis/{api_id}", headers=TENANT, json={**body, **more})


def _echo(client: TestClient, api_id: str, xml: str, **more: object) -> None:
    assert _api(client, api_id, **more).status_code == 200
    operation = {"name": "Echo", "method": "POST", "url_template": "/echo"}
    assert client.put(f"{ADMIN}/apis/{api_id}/operations/echo", headers=TENANT, json=operation).status_code == 200
    saved = client.put(f"{ADMIN}/policies/api/{api_id}", headers=TENANT, json={"xml": xml})
    assert saved.status_code == 200, saved.text


# --- API display names ----------------------------------------------------------


@pytest.mark.parametrize("name", ["Orders", "orders", "ORDERS"])
def test_a_second_api_with_the_same_display_name_is_refused_whatever_its_case(client: TestClient, name: str) -> None:
    assert _api(client, "first", name="Orders").status_code == 200
    refused = _api(client, "second", name=name)
    assert refused.status_code == 400
    assert refused.json()["detail"] == f"API with specified name '{name}' already exists"


def test_an_api_keeps_its_own_name_and_versions_of_one_set_share_one(client: TestClient) -> None:
    assert _api(client, "first", name="Orders").status_code == 200
    assert _api(client, "first", name="Orders").status_code == 200
    version_set = {"display_name": "Billing", "versioning_scheme": "segment"}
    assert client.put(f"{ADMIN}/api-version-sets/billing", headers=TENANT, json=version_set).status_code == 200
    for version in ("v1", "v2"):
        made = _api(client, f"billing-{version}", name="Billing", api_version_set="billing", api_version=version)
        assert made.status_code == 200, made.text


# --- subscription owner ---------------------------------------------------------

WHO = (
    '<policies><inbound><base /><return-response><set-status code="200" reason="OK" />'
    '<set-body>@(context.User == null ? "null" : context.User.Id)</set-body></return-response></inbound>'
    + SECTIONS
    + "</policies>"
)


def _subscription(client: TestClient, sub_id: str, **more: object) -> httpx.Response:
    body = {"id": sub_id, "name": sub_id, "all_apis": True, "primary_key": f"{sub_id}-key", **more}
    return client.post(f"{ADMIN}/subscriptions", headers=TENANT, json=body)


def test_a_subscription_has_a_user_only_when_it_names_an_owner(client: TestClient) -> None:
    _echo(client, "who", WHO)
    user = {"email": "ada@example.invalid", "first_name": "Ada", "last_name": "L"}
    assert client.put(f"{ADMIN}/users/ada", headers=TENANT, json=user).status_code == 200
    assert _subscription(client, "ownerless").status_code == 200
    assert _subscription(client, "owned", owner_id="ada").status_code == 200

    assert client.post("/who/echo", headers={"Ocp-Apim-Subscription-Key": "ownerless-key"}).text == "null"
    assert client.post("/who/echo", headers={"Ocp-Apim-Subscription-Key": "owned-key"}).text == "ada"


def test_a_subscription_for_an_unknown_owner_is_refused(client: TestClient) -> None:
    refused = _subscription(client, "orphan", owner_id="nobody")
    assert refused.status_code == 400 and refused.json()["detail"] == "User not found"


# --- policy scope ---------------------------------------------------------------

CROSS_DOMAIN = "<policies><inbound><cross-domain /><base /></inbound>" + SECTIONS + "</policies>"


@pytest.mark.parametrize("scope", ["api/scoped", "operation/scoped:echo"])
def test_cross_domain_is_refused_below_global_scope(client: TestClient, scope: str) -> None:
    _echo(client, "scoped", "<policies><inbound><base /></inbound>" + SECTIONS + "</policies>")
    refused = client.put(f"{ADMIN}/policies/{scope}", headers=TENANT, json={"xml": CROSS_DOMAIN})
    assert refused.status_code == 400
    assert refused.json()["detail"] == (
        "Error in element 'cross-domain' on line 1, column 21: Policy is not allowed in the specified scope"
    )


def test_cross_domain_is_accepted_at_global_scope_and_reported_where_it_stands(client: TestClient) -> None:
    saved = client.put(f"{ADMIN}/policies/gateway/global", headers=TENANT, json={"xml": CROSS_DOMAIN})
    assert saved.status_code == 200, saved.text
    _api(client, "scoped")
    sample = "<policies>\n    <inbound>\n        <cross-domain />\n        <base />\n    </inbound>\n</policies>"
    refused = client.put(f"{ADMIN}/policies/api/scoped", headers=TENANT, json={"xml": sample})
    assert "on line 3, column 10" in refused.json()["detail"]
    commented = "<policies><inbound><!-- <cross-domain /> --><base /></inbound></policies>"
    assert client.put(f"{ADMIN}/policies/api/scoped", headers=TENANT, json={"xml": commented}).status_code == 200


# --- members of an uncast context variable --------------------------------------

NO_DEFINITION = (
    "'object' does not contain a definition for '{0}' and no extension method '{0}' accepting a first argument "
    "of type 'object' could be found (are you missing a using directive or an assembly reference?)"
)
NOT_SUPPORTED = "Usage of member '' of type 'System.Object' is not supported within expressions"


@pytest.mark.parametrize(
    ("expression", "problem"),
    [
        ('@(context.Variables["t"].Claims["role"].ToString())', NO_DEFINITION.format("Claims")),
        ('@(context.Variables["t"].Length.ToString())', NO_DEFINITION.format("Length")),
        ('@(context.Variables["t"]?.Body.ToString())', NO_DEFINITION.format("Body")),
        ('@(context.Variables.GetValueOrDefault("t").Foo.ToString())', NO_DEFINITION.format("Foo")),
        ('@(context.Variables["t"].ToString())', NOT_SUPPORTED),
        ('@(context.Variables["t"].Equals(null).ToString())', NOT_SUPPORTED),
        ('@(((Jwt)context.Variables["t"]).Claims["role"].First())', None),
        ('@(context.Variables.GetValueOrDefault<string>("t").Length.ToString())', None),
        ('@((string)context.Variables["t"])', None),
        ('@("context.Variables[\\"t\\"].Claims")', None),
    ],
)
def test_a_member_read_off_an_uncast_variable_does_not_compile(expression: str, problem: str | None) -> None:
    assert object_member_error(expression) == problem


def test_a_policy_reading_a_member_off_an_uncast_variable_is_refused_naming_its_policy(client: TestClient) -> None:
    _api(client, "typed")
    xml = (
        "<policies><inbound><base /></inbound><backend><base /></backend><outbound><base />"
        '<choose><when condition=\'@(context.Variables["token"].Claims["role"].Contains("admin"))\'>'
        "<set-body>admin</set-body></when></choose></outbound><on-error><base /></on-error></policies>"
    )
    refused = client.put(f"{ADMIN}/policies/api/typed", headers=TENANT, json={"xml": xml})
    assert refused.status_code == 400
    assert refused.json()["detail"] == "Error in element 'choose': " + NO_DEFINITION.format("Claims")
    cast = xml.replace('context.Variables["token"].Claims', '((Jwt)context.Variables["token"]).Claims')
    assert client.put(f"{ADMIN}/policies/api/typed", headers=TENANT, json={"xml": cast}).status_code == 200


# --- how a saved policy is returned ---------------------------------------------


@pytest.mark.parametrize("case", sorted(FORMAT_CASES))
def test_a_policy_is_laid_out_as_azure_returned_it(case: str) -> None:
    assert format_policy_rawxml(FORMAT_CASES[case]["sent"]) == FORMAT_CASES[case]["returned"]


def test_a_saved_policy_and_fragment_are_read_back_in_that_layout(client: TestClient) -> None:
    case = FORMAT_CASES["single-quoted-expr"]
    _echo(client, "layout", case["sent"])
    assert client.get(f"{ADMIN}/policies/api/layout", headers=TENANT).json()["xml"] == case["returned"]
    fragment = FORMAT_CASES["fragment"]
    saved = client.put(f"{ADMIN}/policy-fragments/shared", headers=TENANT, json={"xml": fragment["sent"]})
    assert saved.status_code == 200, saved.text
    assert client.get(f"{ADMIN}/policy-fragments/shared", headers=TENANT).json()["xml"] == fragment["returned"]


def test_reading_a_policy_back_does_not_change_what_runs(client: TestClient) -> None:
    xml = (
        '<policies><inbound><base /><set-header name="x-kept" exists-action="override"><value>  two  spaces  </value>'
        "</set-header></inbound>" + SECTIONS + "</policies>"
    )
    _echo(client, "kept", xml)
    before = client.post("/kept/echo").json()["headers"]["x-kept"]
    returned = client.get(f"{ADMIN}/policies/api/kept", headers=TENANT).json()["xml"]
    assert client.put(f"{ADMIN}/policies/api/kept", headers=TENANT, json={"xml": returned}).status_code == 200
    assert client.post("/kept/echo").json()["headers"]["x-kept"] == before
    assert client.get(f"{ADMIN}/policies/api/kept", headers=TENANT).json()["xml"] == returned


# --- listTrace ------------------------------------------------------------------


def _trace(client: TestClient, api_id: str, **call: object) -> dict:
    token = client.post(f"{ADMIN}/gateways/managed/listDebugCredentials", headers=TENANT, json={"apiId": api_id})
    traced = client.post(f"/{api_id}/echo", headers={"Apim-Debug-Authorization": token.json()["token"]}, **call)
    listed = client.post(
        f"{ADMIN}/gateways/managed/listTrace", headers=TENANT, json={"traceId": traced.headers["Apim-Trace-Id"]}
    )
    assert listed.status_code == 200, listed.text
    return listed.json()


def test_list_trace_answers_in_azures_shape(client: TestClient) -> None:
    backend = http_url("upstream")
    xml = (
        f'<policies><inbound><set-backend-service base-url="{backend}" />'
        '<set-variable name="chosen" value="trace-value" /><set-header name="x-authored">'
        '<value>@((string)context.Variables["chosen"])</value></set-header></inbound></policies>'
    )
    _echo(client, "traced", xml)
    trace = _trace(client, "traced", content=b"body")

    assert set(trace) == {"serviceName", "traceId", "traceEntries"}
    assert list(trace["traceEntries"]) == ["inbound", "backend", "outbound"]
    assert all(set(entry) == {"source", "timestamp", "elapsed", "data"} for entry in trace["traceEntries"]["inbound"])
    inbound = [(entry["source"], entry["data"]) for entry in trace["traceEntries"]["inbound"]]
    assert [source for source, _ in inbound] == [
        "api-inspector",
        "api-inspector",
        "graphql-configuration-setup",
        "set-backend-service",
        "set-variable",
        "set-header",
        "set-header",
    ]
    assert inbound[1][1]["configuration"]["api"]["from"] == "/traced"
    assert inbound[1][1]["configuration"]["operation"] == {"method": "POST", "uriTemplate": "/echo"}
    assert inbound[2][1] == "Skipping GraphQL creation for non-GraphQL API request"
    assert inbound[3][1] == {
        "message": "Backend service URL was changed.",
        "oldBackendServiceUrl": backend,
        "newBackendServiceUrl": backend,
        "request": {"url": backend + "/echo"},
    }
    assert inbound[4][1] == {
        "message": "Context variable was successfully set.",
        "name": "chosen",
        "value": "trace-value",
    }
    assert inbound[5][1] == {
        "message": "Expression was successfully evaluated.",
        "expression": '(string)context.Variables["chosen"]',
        "value": "trace-value",
    }
    assert inbound[6][1] == {
        "message": "Specified value was assigned to the header (see below).",
        "header": {"name": "x-authored", "value": "trace-value"},
    }
    forwarded, answered = trace["traceEntries"]["backend"]
    assert forwarded["source"] == "request-forwarder" and forwarded["data"]["request"]["url"] == backend + "/echo"
    assert answered["source"] == "forward-request"
    assert answered["data"]["response"]["status"] == {"code": 200, "reason": "OK"}
    assert trace["traceEntries"]["outbound"][-1] == {
        **trace["traceEntries"]["outbound"][-1],
        "source": "transfer-response",
        "data": {"message": "Response has been sent to the caller in full"},
    }


def test_a_response_returned_from_inbound_has_no_backend_section(client: TestClient) -> None:
    xml = (
        '<policies><inbound><base /><return-response><set-status code="200" reason="OK" />'
        "<set-body>done</set-body></return-response></inbound>" + SECTIONS + "</policies>"
    )
    _echo(client, "returned", xml)
    trace = _trace(client, "returned")

    assert list(trace["traceEntries"]) == ["inbound", "outbound"]
    tail = [(entry["source"], entry["data"]) for entry in trace["traceEntries"]["inbound"]][-3:]
    assert tail == [
        ("set-status", {"message": ["Response status code was set to 200", "Response status reason was set to 'OK'"]}),
        ("set-body", "Set-Body policy was applied"),
        (
            "return-response",
            {
                "message": "Return response was applied",
                "response": {
                    "status": {"code": "OK", "reason": "OK"},
                    "headers": [{"name": "Content-Length", "value": "4"}],
                },
            },
        ),
    ]


def test_the_bare_name_request_does_not_compile(client: TestClient) -> None:
    """Learn's throttling sample reads `request.Headers`; a live APIM refuses it at save."""
    _api(client, "named")
    xml = (
        '<policies><inbound><base /><rate-limit-by-key calls="5" renewal-period="60" '
        'counter-key=\'@(request.Headers.GetValueOrDefault("Rate-Key",""))\' /></inbound>' + SECTIONS + "</policies>"
    )
    refused = client.put(f"{ADMIN}/policies/api/named", headers=TENANT, json={"xml": xml})
    assert refused.status_code == 400
    assert refused.json()["detail"] == (
        "Error in element 'rate-limit-by-key': The name 'request' does not exist in the current context"
    )
    fixed = xml.replace("@(request.", "@(context.Request.")
    assert client.put(f"{ADMIN}/policies/api/named", headers=TENANT, json={"xml": fixed}).status_code == 200


_PLACEMENT_REASONS = (
    "Policy is not allowed in the specified scope",
    "Policy is not allowed in this section",
    "Only one policy statement of this type is allowed per section",
    "There has to be one-to-one correspondence",
    "backend section allows only one policy to be specified",
)


def _placement_attempts() -> list[dict]:
    path = Path(__file__).parent / "fixtures/azure_capture/placement.jsonl"
    return [row for row in map(json.loads, path.read_text().splitlines()) if "xml" in row]


def test_a_policy_is_refused_for_its_place_exactly_as_a_live_apim_refused_it() -> None:
    """Every element at each scope and section, saved once and twice, on a live service (2026-12-05).

    Azure's other refusals in the capture, a missing logger or certificate, are not placement.
    """
    from app.management_service import placement_refusal

    differences = []
    for row in _placement_attempts():
        details = row.get("refusal", {}).get("details") or [{}]
        azure = details[0].get("message") if "refusal" in row else None
        if azure is not None and not any(reason in azure for reason in _PLACEMENT_REASONS):
            continue
        ours = placement_refusal(row["xml"], row["scope"])
        if ours != azure:
            differences.append((row["element"], row["scope"], row.get("section"), azure, ours))
    assert differences == []


# --- gateway errors: status, body and context.LastError ----------------------

CAPTURE = Path(__file__).parent / "fixtures/azure_capture"
CAPTURED_AT = (2026, 12, 5, 17, 5, 51)
# Where the simulator is knowingly not the live service, and why.
_NOT_COMPARED = {
    "root": "the simulator serves a page naming its own endpoints at /",
    "set-body-liquid": "liquid templates are not implemented",
    "cache-value": "Azure's internal cache missed a value stored earlier in the same request",
}
_FIELDS_NOT_COMPARED = {
    "authentication-managed-identity": {"Message"},  # names the live service's identity setup
    "send-service-bus-message": {"Reason", "Message"},  # the live namespace did not resolve; ours has no broker
}


# Azure goes on to say where its JSON parser stopped; the simulator's parser is not that one.
_MESSAGE_STARTS = {"body-not-json"}


CAPTURE_SIGNING_KEY = "local-guide-signing-key-at-least-32-bytes"  # the policy lab's, as in capture.py


def _captured_token(placeholder: re.Match[str]) -> str:
    """The test JWT a placeholder stands for: `<jwt [tampered] claim=value ...>`, signed with the lab's key."""
    import jwt

    words = placeholder.group(1).split()
    claims = dict(word.split("=", 1) for word in words if "=" in word)
    token = jwt.encode(
        {name: int(value) if value.isdigit() else value for name, value in claims.items()},
        CAPTURE_SIGNING_KEY,
        algorithm="HS256",
    )
    return token[:-4] + "AAAA" if "tampered" in words else token


def _captured_rows() -> list[dict]:
    """The recorded calls, with the tokens they sent put back in place of their placeholders."""
    text = re.sub(r"<jwt ([^>]*)>", _captured_token, (CAPTURE / "traces.jsonl").read_text())
    return [json.loads(line) for line in text.splitlines()]


def _captured_backend(request: httpx.Request) -> httpx.Response:
    """The capture's backend: one port refuses, one host times out, `.invalid` does not resolve."""
    if request.url.port == 1:
        raise httpx.ConnectError("refused", request=request)
    if request.url.host == "10.255.255.1":
        raise httpx.ReadTimeout("timeout", request=request)
    if request.url.host.endswith(".invalid"):
        raise httpx.ConnectError("[Errno -2] Name or service not known", request=request)
    headers = {"server": "mock", "content-type": "application/json"}
    if request.url.path.endswith("/fail"):
        return httpx.Response(503, content=json.dumps({"status": "unavailable"}), headers=headers)
    return httpx.Response(200, json={"ok": True, "body": request.content.decode("utf-8", "replace")}, headers=headers)


def _captured_config(rows: list[dict]) -> GatewayConfig:
    from app.config import ApiConfig, BackendConfig, OperationConfig

    operations = {}
    for row in rows:
        if row["kind"] != "saved" or "refusal" in row or row["scenario"] in _NOT_COMPARED:
            continue
        call = next(r for r in rows if r["kind"] == "call" and r["scenario"] == row["scenario"])
        operations[row["scenario"]] = OperationConfig(
            name=row["scenario"],
            method=call["request"]["method"],
            url_template="/" + call["request"]["path"].split("?")[0].split("/", 2)[2],
            policies_xml=row["xml"],
        )
    return GatewayConfig(
        allow_anonymous=True,
        backends={"capture-backend": BackendConfig(url="http://192.0.2.10:8080/api/by-id")},
        policy_fragments={
            "capture-fragment": '<fragment><set-header name="X-Fragment" exists-action="override">'
            "<value>included</value></set-header></fragment>"
        },
        apis={
            "capture-policies": ApiConfig(
                name="Capture",
                path="capture-policies",
                subscription_required=False,
                upstream_base_url="http://192.0.2.10:8080/api",
                policies_xml=(CAPTURE / "api-policy.xml").read_text(),
                operations=operations,
            )
        },
    )


def _steady(text: object) -> str:
    """Text without what changes from call to call: IDs, times of day and layout."""
    text = re.sub(r"[0-9a-f]{8}-[0-9a-f-]{27}", "<id>", str(text))
    return re.sub(r"\s+", " ", re.sub(r"\d\d:\d\d:\d\d", "<time>", text)).strip()


def _last_error_differences(row: dict, ours: dict) -> dict:
    """LastError fields that differ; a .NET stack trace after the message is not the simulator's to give."""
    azure = json.loads(row["body"])
    skipped = _FIELDS_NOT_COMPARED.get(row["scenario"], set())
    differences = {
        name: (value, ours.get(name))
        for name, value in azure.items()
        if name not in skipped and _steady(str(value).split("\r\n")[0]) != _steady(ours.get(name))
    }
    if row["scenario"] in _MESSAGE_STARTS and azure["Message"].startswith(str(ours.get("Message"))):
        differences.pop("Message", None)
    return differences


def _call_difference(row: dict, got: httpx.Response) -> object:
    if got.status_code != row["status"]:
        return ("status", row["status"], got.status_code, got.text[:200])
    if '"ok": true' in row["body"] or (row["status"] < 400 and not row["dump"]):
        return None
    if row["dump"] and row["body"].lstrip().startswith("{") and "Source" in row["body"]:
        return _last_error_differences(row, got.json()) or None
    return None if _steady(row["body"]) == _steady(got.text) else ("body", row["body"], got.text)


def test_gateway_errors_answer_as_a_live_apim_answered_them(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every captured call: the status, the error body, and context.LastError as on-error saw it.

    The capture (tests/fixtures/azure_capture) covers each policy's refusals,
    expressions that throw, backends that refuse, time out or do not resolve,
    and requests that match no operation.
    """
    import datetime

    import jwt.api_jwt

    import app.policy_jwt

    class Captured(datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.datetime(*CAPTURED_AT, tzinfo=tz)

    monkeypatch.setattr(jwt.api_jwt, "datetime", Captured)
    monkeypatch.setattr(app.policy_jwt, "datetime", Captured)
    monkeypatch.setattr("app.policy_flow.retry_sleep", _no_sleep, raising=False)
    rows = _captured_rows()
    gateway = create_app(
        config=_captured_config(rows),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(_captured_backend)),
    )
    differences = {}
    with TestClient(gateway, client=("192.0.2.20", 50000)) as caller:
        for row in rows:
            if row["kind"] != "call" or "status" not in row or row["scenario"] in _NOT_COMPARED:
                continue
            request = row["request"]
            got = caller.request(
                request["method"], request["path"], content=row["request_body"].encode(), headers=request["headers"]
            )
            difference = _call_difference(row, got)
            if difference:
                differences[f"{row['scenario']}[{row['call']}{'d' if row['dump'] else ''}]"] = difference
    assert differences == {}


async def _no_sleep(seconds: float) -> None:
    return None
