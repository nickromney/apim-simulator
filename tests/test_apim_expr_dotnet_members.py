"""Expressions reach only the members the .NET types have.

The runtime holds C# values as Python dicts, lists and strings, and its own
views carry lower-case working members. A .NET member is never lower-case, so
an expression that names a lower-case member is naming Python's (`pop`,
`clear`, `update`) or the simulator's (`clock`, `dictionary`), which a live
gateway would refuse to compile. Each case runs through the evaluator and
through a gateway request, traced and untraced.
"""

from __future__ import annotations

import base64
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from management_auth import OPERATOR

from app.apim_expr import build_expression_context, evaluate_apim_expression
from app.config import ApiConfig, GatewayConfig, OperationConfig
from app.control_plane import ControlPlaneConfig
from app.main import create_app
from app.policy import PolicyRequest


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


# Put together here so that no token-shaped literal sits in the file. The signature is not a real one.
_JWT = ".".join(
    (
        _b64url(b'{"alg":"HS256","typ":"JWT"}'),
        _b64url(b'{"sub":"user-1","roles":["a","b"]}'),
        _b64url(b"signature"),
    )
)


def _request(**overrides: Any) -> PolicyRequest:
    fields: dict[str, Any] = {
        "method": "POST",
        "path": "/items",
        "query": {"q": "1"},
        "headers": {"x-key": "demo", "Authorization": f"Bearer {_JWT}"},
        "variables": {},
        "policy_variables": {"v": "x", "obj": None},
        "body": b'{"a":1}',
    }
    fields.update(overrides)
    return PolicyRequest(**fields)


def _evaluate(expression: str, request: PolicyRequest | None = None) -> Any:
    return evaluate_apim_expression(expression, build_expression_context(request or _request()))


_MESSAGE = "@(context.LastError.Message)"
_SOURCE_REASON_MESSAGE = (
    "@(context.LastError.Source + &quot;|&quot; + context.LastError.Reason + &quot;|&quot; + context.LastError.Message)"
)


def _gateway(inbound: str, *, body: bytes = b'{"a":1}', on_error: str = _MESSAGE) -> list[tuple[int, str]]:
    """The reply to one request untraced and one traced, with on-error returning `on_error` (LastError.Message)."""
    policy = (
        f"<policies><inbound>{inbound}</inbound><backend><forward-request /></backend><outbound />"
        '<on-error><return-response><set-status code="500" />'
        f"<set-body>{on_error}</set-body></return-response></on-error></policies>"
    )
    cfg = GatewayConfig(
        allow_anonymous=True,
        control_plane=ControlPlaneConfig(enabled=True),
        apis={
            "s": ApiConfig(
                subscription_required=False,
                name="S",
                path="s",
                upstream_base_url="http://backend",
                policies_xml=policy,
                operations={"e": OperationConfig(name="E", method="POST", url_template="/e")},
            )
        },
    )
    transport = httpx.MockTransport(lambda request: httpx.Response(200, text="backend"))
    app = create_app(config=cfg, http_client=httpx.AsyncClient(transport=transport))
    with TestClient(app) as client:
        plain = client.post("/s/e", content=body, headers={"x-key": "demo"})
        token = client.post(
            "/apim/management/gateways/managed/listDebugCredentials", headers=OPERATOR, json={"apiId": "s"}
        ).json()["token"]
        traced = client.post("/s/e", content=body, headers={"x-key": "demo", "Apim-Debug-Authorization": token})
        assert "Apim-Trace-Id" in traced.headers
    return [(plain.status_code, plain.text), (traced.status_code, traced.text)]


# --- Python and simulator members are refused -------------------------------

_REFUSED = [
    ('@(context.Variables.pop("v"))', "pop"),
    ("@(context.Variables.clear())", "clear"),
    ("@(context.Variables.update(context.Variables))", "update"),
    ('@(context.Variables.setdefault("w", 1))', "setdefault"),
    ("@(context.Variables.popitem())", "popitem"),
    ("@(context.Variables.items())", "items"),
    ("@(context.Variables.keys())", "keys"),
    ("@(context.Variables.values())", "values"),
    ('@(context.Variables.get("v"))', "get"),
    ("@(context.Variables.copy())", "copy"),
    ("@(context.Variables.dictionary)", "dictionary"),
    ('@(context.Request.Headers.pop("x-key"))', "pop"),
    ('@(context.Request.Headers["x-key"].clear())', "clear"),
    ('@(context.Request.Headers["x-key"].append("y"))', "append"),
    ("@(context.Request.Url.Query.clear())", "clear"),
    ("@(context.Request.MatchedParameters.clear())", "clear"),
    ("@(context.Response.Headers.clear())", "clear"),
    ('@(context.Request.Body.As<JObject>(preserveContent: true).pop("a"))', "pop"),
    ('@(JObject.Parse("{\\"a\\":1}").clear())', "clear"),
    ('@(JArray.Parse("[1]").pop())', "pop"),
    ('@(context.Request.Headers.GetValueOrDefault("Authorization").AsJwt().Claims.clear())', "clear"),
    ("@(context.Variables.Keys.append(1))", "append"),
    ("@(new Dictionary<string, string>().update(context.Variables))", "update"),
    ('@(context.Variables?.pop("v"))', "pop"),
    ("@(context.Variables?.dictionary)", "dictionary"),
    ("@(context.Request.Headers.Select(h => h.Value.clear()).Count())", "clear"),
    ("@(context.clock.variables)", "clock"),
    ("@(context.Deployment.Region.upper())", "upper"),
    ("@(context.Deployment.Region.encode())", "encode"),
    ("@(DateTime.UtcNow.isoformat())", "isoformat"),
    ("@(Math.max(1, 2))", "max"),
]


@pytest.mark.parametrize(("expression", "member"), _REFUSED)
def test_a_python_or_simulator_member_is_refused(expression: str, member: str) -> None:
    request = _request()
    variables_before = dict(request.policy_variables)
    with pytest.raises(ValueError, match=f"^Unsupported expression member: {member}$"):
        _evaluate(expression, request)
    assert request.policy_variables == variables_before
    assert request.headers == _request().headers


def test_a_python_member_cannot_reach_a_stored_value() -> None:
    """A value a policy stored is shared with later policies; a Python member must not change it."""
    stored = {"a": 1}
    listed = [1, 2]
    request = _request(policy_variables={"obj": stored, "list": listed})
    for expression in (
        '@(((JObject)context.Variables["obj"]).clear())',
        '@(((JArray)context.Variables["list"]).pop())',
        '@{ var o = (JObject)context.Variables["obj"]; o.update(new Dictionary<string, string>()); return 1; }',
    ):
        with pytest.raises(ValueError, match="^Unsupported expression member: "):
            _evaluate(expression, request)
    assert stored == {"a": 1}
    assert listed == [1, 2]


# --- the .NET members still work ---------------------------------------------


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ('@(context.Variables.ContainsKey("v"))', True),
        ('@(context.Variables.GetValueOrDefault("v", "none"))', "x"),
        ('@(context.Variables.GetValueOrDefault<string>("v"))', "x"),
        ('@((string)context.Variables["v"])', "x"),
        ('@(context.Variables.Keys.Contains("v"))', True),
        ("@(context.Variables.Values.Count())", 2),
        ("@(context.Variables.Count)", 2),
        ('@{ object value; return context.Variables.TryGetValue("v", out value) ? (string)value : "no"; }', "x"),
        ('@(context.Request.Headers.GetValueOrDefault("x-key", ""))', "demo"),
        ('@(context.Request.Headers["x-key"][0])', "demo"),
        ('@(context.Request.Headers.ContainsKey("X-KEY"))', True),
        ('@(context.Request.Url.Query.GetValueOrDefault("q", ""))', "1"),
        ("@(context.Request.Url.Query.Keys.First())", "q"),
        ("@(context.Request.MatchedParameters.Count)", 0),
        (
            '@(context.Request.Headers.GetValueOrDefault("Authorization").AsJwt().Claims.GetValueOrDefault("sub", ""))',
            "user-1",
        ),
        ('@(context.Request.Headers.GetValueOrDefault("Authorization").AsJwt().Claims["roles"].Length)', 2),
        ('@((int)context.Request.Body.As<JObject>(preserveContent: true)["a"])', 1),
        ('@(context.Request.Body.As<JObject>(preserveContent: true).Property("a").Name)', "a"),
        ("@(context.Request.Body.As<JObject>(preserveContent: true).Properties().Count())", 1),
        ("@(context.Deployment.Region.ToUpper())", "LOCAL"),
        ('@(context.Deployment.Region.StartsWith("lo"))', True),
        ("@(\"a,b\".Split(',').Last())", "b"),
        ('@(Regex.Split("a1b", "[0-9]")[1])', "b"),
        ("@(Math.Max(1, 2))", 2),
        ('@{ var o = new { name = "n", count = 2 }; return o.name + o.count; }', "n2"),
    ],
)
def test_the_dotnet_members_still_work(expression: str, expected: Any) -> None:
    assert _evaluate(expression) == expected


# --- through the gateway ------------------------------------------------------


def test_a_python_member_fails_the_policy_at_the_gateway_traced_or_not() -> None:
    replies = _gateway(
        '<set-variable name="v" value="x" />'
        '<set-variable name="p" value="@(context.Variables.pop(&quot;v&quot;))" />'
        "<return-response><set-body>unreachable</set-body></return-response>"
    )
    assert replies == [(500, "Expression evaluation failed. Unsupported expression member: pop")] * 2


def test_a_dotnet_member_answers_at_the_gateway_traced_or_not() -> None:
    replies = _gateway(
        '<set-variable name="v" value="x" />'
        "<return-response><set-body>@(context.Variables.ContainsKey(&quot;v&quot;) + &quot;|&quot; + "
        "context.Request.Headers.GetValueOrDefault(&quot;x-key&quot;, &quot;&quot;))</set-body></return-response>"
    )
    assert replies == [(200, "True|demo")] * 2


# --- a body read a second time without preserveContent ------------------------

_NULL_REFERENCE = "Expression evaluation failed. Object reference not set to an instance of an object."


@pytest.mark.parametrize(
    ("message", "expression"),
    [
        ({"body": b"first"}, "@(context.Request.Body.As<string>())"),
        ({"body": b'{"a":1}'}, "@(context.Request.Body.As<JObject>())"),
        ({"body": b"first"}, "@(context.Request.Body.As<byte[]>())"),
        ({"response_body": b"first"}, "@(context.Response.Body.As<string>())"),
        ({"response_body": b'{"a":1}'}, "@(context.Response.Body.As<JObject>())"),
    ],
)
def test_a_body_read_again_by_a_later_expression_is_a_null_reference(
    message: dict[str, bytes], expression: str
) -> None:
    """A read without preserveContent leaves no body: the next expression's read is a NullReferenceException."""
    request = _request(**message)
    evaluate_apim_expression(expression, build_expression_context(request))
    with pytest.raises(ValueError) as failure:
        evaluate_apim_expression(expression, build_expression_context(request))
    assert str(failure.value) == _NULL_REFERENCE


def test_a_body_read_twice_in_one_expression_is_a_null_reference() -> None:
    with pytest.raises(ValueError) as failure:
        _evaluate("@(context.Request.Body.As<string>() + context.Request.Body.As<string>())")
    assert str(failure.value) == _NULL_REFERENCE


def test_a_body_read_again_by_a_later_policy_fails_at_the_gateway_traced_or_not() -> None:
    replies = _gateway(
        '<set-variable name="first" value="@(context.Request.Body.As&lt;string&gt;())" />'
        '<set-variable name="second" value="@(context.Request.Body.As&lt;string&gt;())" />'
        "<return-response><set-body>unreachable</set-body></return-response>"
    )
    assert replies == [(500, _NULL_REFERENCE)] * 2


def test_a_preserved_body_reads_again_at_the_gateway_traced_or_not() -> None:
    replies = _gateway(
        '<set-variable name="first" value="@(context.Request.Body.As&lt;string&gt;(preserveContent: true))" />'
        "<return-response><set-body>@((string)context.Variables[&quot;first&quot;] + &quot;|&quot; + "
        "context.Request.Body.As&lt;string&gt;())</set-body></return-response>"
    )
    assert replies == [(200, '{"a":1}|{"a":1}')] * 2


# --- context.Deployment's object members ----------------------------------------

# The type name a live gateway gave in "Expression return type 'Deployment' is not allowed"
# (2026-12-17), in the namespace it showed for context.GraphQL's objects.
_DEPLOYMENT_TYPE = "Microsoft.WindowsAzure.ApiManagement.Proxy.Gateway.Context.Deployment"


@pytest.mark.parametrize(
    "expression",
    [
        "@(context.Deployment.ToString())",
        "@(Convert.ToString(context.Deployment))",
        '@("" + context.Deployment)',
        '@($"{context.Deployment}")',
    ],
)
def test_deployment_text_is_its_type_name(expression: str) -> None:
    """Deployment does not override ToString, so .NET gives the type's full name."""
    assert _evaluate(expression) == _DEPLOYMENT_TYPE


def test_deployment_hash_code_is_an_int32_that_stays_the_same() -> None:
    first = _evaluate("@(context.Deployment.GetHashCode())")
    assert type(first) is int
    assert -(2**31) <= first < 2**31
    assert _evaluate("@(context.Deployment.GetHashCode())") == first
    assert _evaluate("@(context.Deployment.GetHashCode().ToString())") == str(first)
    assert _evaluate("@(context.Deployment.GetHashCode() == context.Deployment.GetHashCode())") is True


def test_deployment_object_members_at_the_gateway_traced_or_not() -> None:
    replies = _gateway(
        "<return-response><set-body>@(context.Deployment.ToString() + &quot;|&quot; + "
        "context.Deployment.GetHashCode().ToString())</set-body></return-response>"
    )
    assert replies[0] == replies[1]
    status, text = replies[0]
    name, _, hash_code = text.partition("|")
    assert (status, name) == (200, _DEPLOYMENT_TYPE)
    assert -(2**31) <= int(hash_code) < 2**31


# --- a policy that converts an expression's value keeps the expression's failure -----

_NULL_DEREFERENCE = "context.Product.Name.Length"
_POP = "context.Variables.pop(&quot;v&quot;)"


@pytest.mark.parametrize(
    ("source", "inbound"),
    [
        ("set-status", '<set-status code="@({0})" reason="x" />'),
        ("rate-limit-by-key", '<rate-limit-by-key calls="@({0})" renewal-period="60" counter-key="k" />'),
        ("rate-limit-by-key", '<rate-limit-by-key calls="5" renewal-period="@({0})" counter-key="k" />'),
    ],
)
@pytest.mark.parametrize(
    ("expression", "message"),
    [
        # As the frozen gateway (a2fd8ea) reported a null dereference in these attributes.
        (_NULL_DEREFERENCE, _NULL_REFERENCE),
        (_POP, "Expression evaluation failed. Unsupported expression member: pop"),
    ],
)
def test_an_integer_attribute_reports_the_expressions_own_failure(
    source: str, inbound: str, expression: str, message: str
) -> None:
    """Only a value that is not a number is "must be an integer"; a failing expression is the expression's failure."""
    replies = _gateway(inbound.format(expression), on_error=_SOURCE_REASON_MESSAGE)
    assert replies == [(500, f"{source}|ExpressionValueEvaluationFailure|{message}")] * 2


def test_an_integer_attribute_that_is_not_a_number_is_still_refused_as_such() -> None:
    """The gateway's load check refuses such a policy, so this drives the elements directly."""
    from fastapi import HTTPException

    from app.policy_transforms import SetStatus
    from app.policy_values import _validated_policy_int

    request = _request(policy_variables={"v": "x"})
    with pytest.raises(HTTPException, match="set-status code must be an integer"):
        SetStatus(code='@(context.Variables["v"])', reason="x").apply(request)
    with pytest.raises(HTTPException, match="calls must be an integer"):
        _validated_policy_int('@(context.Variables["v"])', request, None, name="calls", minimum=1)
    assert (
        _validated_policy_int(
            '@(context.Variables["n"])', _request(policy_variables={"n": "7"}), None, name="n", minimum=1
        )
        == 7
    )


# --- only the translator's own renames may be lower-case ------------------------


@pytest.mark.parametrize(
    ("expression", "member"),
    [
        ("@(context.request)", "request"),
        ("@(context.variables_get_as)", "variables_get_as"),
        ('@(context.Request.headers_get("x-key"))', "headers_get"),
        ('@(context.Variables["v"].split)', "split"),
        ("@(context.variables)", "variables"),
        ("@(context.Request.Url.path)", "path"),
    ],
)
def test_a_rename_target_written_by_the_expression_is_refused(expression: str, member: str) -> None:
    with pytest.raises(ValueError, match=f"^Unsupported expression member: {member}$"):
        _evaluate(expression)


@pytest.mark.parametrize(
    "expression",
    ["@(context.__renamed_request)", '@(context.Variables["v"].__renamed_split(","))', "@(__renamed_x)"],
)
def test_the_rename_marker_cannot_be_written(expression: str) -> None:
    with pytest.raises(ValueError, match="^Private expression members are not accessible$"):
        _evaluate(expression)


def test_the_rename_marker_inside_a_string_is_text() -> None:
    assert _evaluate('@("context.__renamed_request")') == "context.__renamed_request"


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("@{ var o = new { path = 1 }; return o.path; }", 1),
        ('@{ var o = new { body = "b" }; return o.body; }', "b"),
        ('@{ var o = new { url = "u", split = 2 }; return o.url + o.split; }', "u2"),
        ("@{ var o = new { headers = 3 }; return o.headers + context.Request.Headers.Count; }", 5),
    ],
)
def test_an_anonymous_member_named_like_a_rename_still_works(expression: str, expected: Any) -> None:
    assert _evaluate(expression) == expected


def test_the_renamed_members_still_work() -> None:
    assert _evaluate('@(context.Variables.GetValueOrDefault<string>("v"))') == "x"
    assert _evaluate('@(context.Request.Headers.GetValueOrDefault("x-key", "") + context.Request.Url.Path)') == (
        "demo/items"
    )
    assert _evaluate("@(\"a,b\".Split(',')[1] + context.Request.Method)") == "bPOST"


def test_a_null_conditional_python_member_is_refused_and_changes_nothing() -> None:
    stored = {"a": 1}
    request = _request(headers={"X-A": "a"}, policy_variables={"o": stored})
    for expression, member in (
        ('@(context.Request.Headers.GetValueOrDefault("X-A")?.upper())', "upper"),
        ('@(((JObject)context.Variables["o"])?.clear())', "clear"),
        ('@(((JObject)context.Variables["o"])?.keys)', "keys"),
    ):
        with pytest.raises(ValueError, match=f"^Unsupported expression member: {member}$"):
            _evaluate(expression, request)
    assert stored == {"a": 1}
    assert request.headers == {"X-A": "a"}
    assert _evaluate('@(context.Request.Headers.GetValueOrDefault("X-A")?.ToUpper())', request) == "A"
