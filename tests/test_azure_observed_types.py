"""Expression typing as a live gateway showed it on 2026-12-04.

The lookup answers in tests/fixtures/azure_variable_lookups.json and the
compile verdicts below were recorded from a Developer-tier Azure API Management
service; nothing here is taken from documentation.
"""

from __future__ import annotations

import json
from html import escape
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import GatewayConfig
from app.main import create_app
from app.policy_expr_types import static_type, type_error

LOOKUPS = json.loads((Path(__file__).parent / "fixtures/azure_variable_lookups.json").read_text())["cases"]
ON_ERROR = (
    '<on-error><return-response><set-status code="599" reason="Probe" />'
    '<set-body>@(context.LastError.Reason + ": " + context.LastError.Message)</set-body>'
    "</return-response></on-error>"
)


def _client(operations: dict[str, str]) -> TestClient:
    config = {
        "allow_anonymous": True,
        "subscription": {"required": False},
        "apis": {
            "probe": {
                "subscription_required": False,
                "name": "probe",
                "path": "probe",
                "upstream_base_url": "https://example.invalid",
                "operations": {
                    name: {"name": name, "method": "GET", "url_template": "/" + name, "policies_xml": xml}
                    for name, xml in operations.items()
                },
            }
        },
    }
    return TestClient(create_app(config=GatewayConfig.model_validate(config)))


def _lookup_policy(case: dict) -> str:
    setter = "" if case["stored"] is None else f'<set-variable name="n" value="{case["stored"]}" />'
    body = escape(f"@(Convert.ToString((object)({case['lookup']})))", quote=True)
    return (
        f'<policies><inbound>{setter}<return-response><set-status code="200" reason="OK" />'
        f"<set-body>{body}</set-body></return-response></inbound><backend /><outbound />{ON_ERROR}</policies>"
    )


def test_variable_lookups_answer_as_a_live_gateway_did():
    """Every stored type against every inferred and written lookup type: 78 recorded answers."""
    operations = {f"case{index}": _lookup_policy(case) for index, case in enumerate(LOOKUPS)}
    with _client(operations) as client:
        answers = [client.get(f"/probe/case{index}") for index in range(len(LOOKUPS))]
    got = [(answer.status_code, answer.text) for answer in answers]
    assert got == [(case["status"], case["body"]) for case in LOOKUPS]


# token-quota needs a long. expression -> whether the service compiled it.
TOKEN_QUOTA = {
    "100": True,
    "@(100)": False,
    "@(100L)": True,
    '@(int.Parse("100"))': False,
    '@(long.Parse("100"))': True,
    "@((long)100)": True,
    "@((int)100L)": False,
    '@(context.Variables.GetValueOrDefault<int>("q", 5))': False,
    '@(context.Variables.GetValueOrDefault<long>("q", 5))': True,
    '@((int)context.Variables["q"])': False,
    '@((long)context.Variables["q"])': True,
    '@(Convert.ToInt32("5") + 1L)': True,
    "@(50 * 2)": False,
    '@("100")': False,
    "@(100.0)": False,
    "@(true ? 1 : 2)": False,
    "@{ return 100; }": False,
    "@{ return 100L; }": True,
    '@(context.Variables["q"])': False,
}


@pytest.mark.parametrize(("expression", "compiled"), TOKEN_QUOTA.items())
def test_token_quota_compiles_only_for_a_long(expression: str, compiled: bool):
    assert (type_error("long", expression) is None) is compiled


@pytest.mark.parametrize(
    ("required", "expression", "message"),
    [
        ("long", "@(100)", "Expression return type 'System.Int32' is not allowed"),
        ("long", '@("100")', "Cannot implicitly convert type 'string' to 'long'"),
        (
            "long",
            "@(100.0)",
            "Cannot implicitly convert type 'double' to 'long'. An explicit conversion exists (are you missing a cast?)",
        ),
        (
            "int",
            "@(5L)",
            "Cannot implicitly convert type 'long' to 'int'. An explicit conversion exists (are you missing a cast?)",
        ),
        ("int", "@(true)", "Cannot implicitly convert type 'bool' to 'int'"),
        ("bool", "@(5)", "Cannot implicitly convert type 'int' to 'bool'"),
        ("string", "@(5)", "Cannot implicitly convert type 'int' to 'string'"),
        (
            "string",
            '@(context.Variables["x"])',
            "Cannot implicitly convert type 'object' to 'string'. An explicit conversion exists (are you missing a cast?)",
        ),
        ("literal", "@(5)", "The value '@(5)' is invalid"),
    ],
)
def test_compiler_messages_match(required: str, expression: str, message: str):
    assert type_error(required, expression) == message


@pytest.mark.parametrize(
    "expression",
    [
        "@(context.Request.IpAddress)",
        "@(context.Subscription?.Id ?? context.Request.IpAddress)",
        "@(x => x.Length > 3)",
        "@(SomeHelper(1))",
        "@{ var n = 5; return n; }",
        "@({{named-value}})",
    ],
)
def test_an_expression_whose_type_is_not_settled_is_never_refused(expression: str):
    assert static_type(expression) is None
    assert all(type_error(required, expression) is None for required in ("int", "long", "bool", "string"))


SET_HEADER = (
    '<policies><inbound><set-variable name="x" value="v" /><return-response>'
    '<set-status code="200" reason="OK" /><set-header name="a" exists-action="override">'
    "<value>{value}</value></set-header></return-response></inbound><backend /><outbound /></policies>"
)


def test_a_header_value_must_be_a_string_expression():
    """`@(context.Variables["x"])` is an object: the service asks for `(string)`."""
    operations = {
        "object": SET_HEADER.format(value='@(context.Variables["x"])'),
        "cast": SET_HEADER.format(value='@((string)context.Variables["x"])'),
        "status": SET_HEADER.format(value="@(context.Response.StatusCode)"),
        "method": SET_HEADER.format(value="@(context.Request.Method)"),
    }
    with _client(operations) as client:
        answers = {name: client.get(f"/probe/{name}") for name in operations}
    assert {name: answer.status_code for name, answer in answers.items()} == {
        "object": 500,
        "cast": 200,
        "status": 500,
        "method": 200,
    }
    assert answers["cast"].headers["a"] == "v"


def test_arithmetic_and_formatting_follow_csharp():
    body = (
        '@((1.5 * 2).ToString() + "|" + (10 / 4.0).ToString() + "|" + (7 % 3).ToString() + "|" '
        '+ true.ToString() + "|" + (1L + 2).ToString())'
    )
    json_body = '@(new JObject(new JProperty("a", 1), new JProperty("b", "x")).ToString())'
    wrap = (
        '<policies><inbound><return-response><set-status code="200" reason="OK" />'
        "<set-body>{body}</set-body></return-response></inbound><backend /><outbound /></policies>"
    )
    operations = {"numbers": wrap.format(body=escape(body)), "json": wrap.format(body=escape(json_body))}
    with _client(operations) as client:
        assert client.get("/probe/numbers").text == "3|2.5|1|True|3"
        assert client.get("/probe/json").content == b'{\r\n  "a": 1,\r\n  "b": "x"\r\n}'
