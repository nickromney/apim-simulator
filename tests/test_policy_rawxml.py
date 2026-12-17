"""Policy XML in APIM's rawxml format: expressions are not XML-escaped.

The azurerm provider sends xml_content as rawxml, so Azure accepts these
documents; the simulator must too, without changing well-formed ones.
"""

from __future__ import annotations

import pytest
from defusedxml import ElementTree

from app.policy import parse_policies_xml
from app.policy_rawxml import escape_raw_expressions, parse_policy_xml

RETRY_FROM_TERRAFORM = """<policies>
  <inbound><base /></inbound>
  <backend>
    <retry condition="@(context.Response != null && (context.Response.StatusCode == 429 || context.Response.StatusCode == 503))" count="2" interval="1" first-fast-retry="true">
      <set-variable name="attempt" value="@(context.Variables.GetValueOrDefault&lt;int&gt;(&quot;attempt&quot;, 0) + 1)" />
      <forward-request buffer-request-body="true" />
    </retry>
  </backend>
  <outbound><base /></outbound>
</policies>"""


def test_raw_ampersands_in_an_attribute_expression_parse() -> None:
    document = parse_policies_xml(RETRY_FROM_TERRAFORM)
    retry = document.backend[0]
    assert "&&" in retry.condition.expression


def test_raw_quotes_and_generics_in_attribute_expressions_are_escaped() -> None:
    xml = '<policies><inbound><set-variable name="n" value="@(context.Variables.GetValueOrDefault<int>("n", 0) > 1)" /></inbound></policies>'
    root = parse_policy_xml(xml)
    assert root.find("inbound/set-variable").attrib["value"] == (
        '@(context.Variables.GetValueOrDefault<int>("n", 0) > 1)'
    )


def test_raw_generics_in_element_text_expressions_are_escaped() -> None:
    xml = (
        "<policies><inbound><set-header name='x' exists-action='override'>"
        '<value>@(context.Request.Body.As<string>(preserveContent: true).Length < 10 ? "a" : "b")</value>'
        "</set-header></inbound></policies>"
    )
    root = parse_policy_xml(xml)
    assert root.find("inbound/set-header/value").text.startswith("@(context.Request.Body.As<string>")


def test_brackets_inside_csharp_strings_do_not_end_the_expression() -> None:
    xml = '<policies><inbound><choose><when condition="@(context.Request.Headers.GetValueOrDefault("x", ")") == ")" && true)" /></choose></inbound></policies>'
    root = parse_policy_xml(xml)
    assert root.find("inbound/choose/when").attrib["condition"].endswith('== ")" && true)')


def test_multi_statement_expression_with_verbatim_string() -> None:
    xml = '<policies><inbound><set-variable name="v" value="@{ var p = @"a""b"; return p.Length > 1 && true; }" /></inbound></policies>'
    root = parse_policy_xml(xml)
    assert root.find("inbound/set-variable").attrib["value"] == '@{ var p = @"a""b"; return p.Length > 1 && true; }'


def test_well_formed_documents_are_not_rewritten() -> None:
    xml = (
        '<policies><inbound><set-body>@(&quot;a&quot; + "&lt;b&gt;")</set-body><!-- @(x && y) --></inbound></policies>'
    )
    # Entities already present, and comments, are kept verbatim.
    assert escape_raw_expressions(xml) == xml
    assert ElementTree.tostring(parse_policy_xml(xml)) == ElementTree.tostring(ElementTree.fromstring(xml))


def test_cdata_and_plain_text_with_at_signs_are_left_alone() -> None:
    xml = "<policies><inbound><set-body><![CDATA[a && b < c]]></set-body><set-body>mail me @(at) x && y</set-body></inbound></policies>"
    assert "<![CDATA[a && b < c]]>" in escape_raw_expressions(xml)
    with pytest.raises(ElementTree.ParseError):
        parse_policy_xml(xml)


def test_unrecoverable_documents_report_the_original_parse_error() -> None:
    with pytest.raises(ElementTree.ParseError) as excinfo:
        parse_policy_xml('<policies><inbound><when condition="@(a && b)"></inbound>')
    # The strict error is reported: it points at the raw && the author wrote.
    assert "column 41" in str(excinfo.value)


# Every caller that reads policy text has to accept what the parser accepts.
RAW_WHEN = (
    '<choose><when condition="@(context.Request.Method != null && context.Request.Method == "GET")">'
    '<set-header name="x-raw" exists-action="override"><value>yes</value></set-header></when></choose>'
)
RAW_POLICY = f"<policies><inbound><!-- keep -->{RAW_WHEN}</inbound></policies>"


def test_config_load_accepts_a_raw_fragment() -> None:
    from app.config import GatewayConfig, validate_policy_config

    validate_policy_config(GatewayConfig.model_validate({"policy_fragments": {"raw": RAW_WHEN}}))


def test_product_artifact_export_accepts_a_raw_policy() -> None:
    from app.config import GatewayConfig
    from app.product_artifacts import export_product_artifact

    cfg = GatewayConfig.model_validate({"products": {"shop": {"name": "Shop", "policies_xml": RAW_POLICY}}})
    assert export_product_artifact(cfg, "shop")["product"]["policies_xml"] == RAW_POLICY


def test_graphql_resolver_accepts_a_raw_expression() -> None:
    from app.graphql_resolver_policy import resolver_root

    url = '@(context.GraphQL.Arguments["id"] != null && true ? "http://data.local/1" : "http://data.local/2")'
    root = resolver_root(
        "<http-data-source><http-request><set-method>GET</set-method>"
        f"<set-url>{url}</set-url></http-request></http-data-source>"
    )
    assert root.find("http-request/set-url").text == url


def test_mock_response_edit_accepts_a_raw_policy_and_keeps_comments() -> None:
    from fastapi.testclient import TestClient
    from management_auth import OPERATOR

    from app.config import GatewayConfig
    from app.main import create_app

    cfg = GatewayConfig.model_validate(
        {
            "control_plane": {"enabled": True},
            "apis": {
                "a": {
                    "name": "a",
                    "path": "a",
                    "upstream_base_url": "http://backend",
                    "operations": {
                        "o": {"name": "o", "method": "GET", "url_template": "/o", "policies_xml": RAW_POLICY}
                    },
                }
            },
        }
    )
    app = create_app(config=cfg)
    with TestClient(app) as client:
        response = client.put(
            "/apim/management/apis/a/operations/o/mock-response",
            headers=OPERATOR,
            json={"enabled": True, "status_code": 200, "content_type": "application/json"},
        )
    assert response.status_code == 200, response.text
    saved = app.state.gateway_config.apis["a"].operations["o"].policies_xml
    assert "<!-- keep -->" in saved and "<mock-response" in saved
    when = parse_policy_xml(saved).find("inbound/choose/when")
    assert when.attrib["condition"] == '@(context.Request.Method != null && context.Request.Method == "GET")'
