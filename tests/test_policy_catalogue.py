"""One table of policy elements, read by the parser, error handling, reference checks and the compat report."""

from __future__ import annotations

import pytest
from fastapi import HTTPException

from app.compat_report import _analyze_policy_tag
from app.config import GatewayConfig, validate_policy_config
from app.config_references import policy_references
from app.policy import parse_policies_xml
from app.policy_catalogue import CATALOGUE, backend_attribute, policy_element
from app.policy_errors import ERROR_RESPONSE_POLICIES

SECTIONS = ("inbound", "backend", "outbound", "on-error")


def _parse_error(tag: str, section: str) -> str:
    """The parser's complaint about a bare element in a section, or '' when it parses."""
    try:
        parse_policies_xml(f"<policies><{section}><{tag} /></{section}></policies>")
    except HTTPException as exc:
        return str(exc.detail)
    return ""


def test_alias_spellings_resolve_to_one_element() -> None:
    element = policy_element("azure-openai-token-limit")

    assert element is policy_element("llm-token-limit")
    assert element is not None
    assert element.name == "llm-token-limit"
    assert policy_element("no-such-policy") is None


def test_every_catalogued_element_is_claimed_by_a_parser() -> None:
    unclaimed = [
        tag
        for element in CATALOGUE
        for tag in (element.name, *element.aliases)
        if "Unsupported policy element" in _parse_error(tag, element.sections[0])
    ]

    assert unclaimed == []


def test_every_parser_table_entry_is_catalogued() -> None:
    from app.policy import _CONSTANT_ELEMENTS, _ELEMENT_PARSERS

    assert [tag for tag in (*_ELEMENT_PARSERS, *_CONSTANT_ELEMENTS) if policy_element(tag) is None] == []


def test_an_element_outside_the_catalogue_is_unsupported() -> None:
    assert _parse_error("publish-to-dapr", "inbound") == "Unsupported policy element: publish-to-dapr"


def test_sections_are_enforced_from_the_catalogue() -> None:
    wrong_section = [
        (tag, section)
        for element in CATALOGUE
        for tag in (element.name, *element.aliases)
        for section in SECTIONS
        if section not in element.sections
        and "not allowed in" not in _parse_error(tag, section)
        # forward-request keeps its own wording
        and "only supported in the backend section" not in _parse_error(tag, section)
    ]

    assert wrong_section == []
    assert _parse_error("rewrite-uri", "outbound") == "rewrite-uri is not allowed in outbound section"


def test_once_per_section_comes_from_the_catalogue() -> None:
    twice = "<policies><inbound><cors /><cors /></inbound></policies>"
    with pytest.raises(HTTPException) as caught:
        parse_policies_xml(
            twice.replace("<cors />", "<cors><allowed-origins><origin>*</origin></allowed-origins></cors>")
        )
    assert caught.value.detail == "cors can be used only once per section"
    assert {element.name for element in CATALOGUE if element.once_per_section} == {
        "rate-limit",
        "quota",
        "cors",
        "validate-parameters",
        "validate-status-code",
        "cache-lookup",
        "cache-store",
        "validate-headers",
        "authentication-basic",
        "llm-semantic-cache-lookup",
        "llm-semantic-cache-store",
    }


def test_refusals_that_count_as_errors_come_from_the_catalogue() -> None:
    assert ERROR_RESPONSE_POLICIES == {
        "rate-limit",
        "rate-limit-by-key",
        "quota",
        "quota-by-key",
        "ip-filter",
        "check-header",
        "validate-jwt",
        "validate-azure-ad-token",
        "validate-client-certificate",
        "validate-content",
        "validate-parameters",
        "validate-headers",
        "validate-status-code",
        "llm-token-limit",
        "llm-content-safety",
        "limit-concurrency",
    }


def test_backend_attributes_cover_aliases() -> None:
    assert backend_attribute("set-backend-service") == "backend-id"
    assert backend_attribute("llm-content-safety") == "backend-id"
    assert backend_attribute("llm-semantic-cache-lookup") == "embeddings-backend-id"
    assert backend_attribute("azure-openai-semantic-cache-lookup") == "embeddings-backend-id"
    assert backend_attribute("set-header") is None


def test_compat_report_reads_implemented_elements_from_the_catalogue() -> None:
    def status(tag: str) -> str:
        found: list = []
        _analyze_policy_tag(tag, "gateway", found)
        return found[0].status

    assert status("llm-content-safety") == "supported"
    assert status("azure-openai-token-limit") == "supported"
    assert status("when") == "supported"
    assert status("limit-concurrency") == "supported"
    assert status("wait") == "supported"
    assert status("publish-to-dapr") == "unsupported"


def test_workspace_isolation_sees_every_backend_attribute() -> None:
    """A workspace API cannot reach another workspace's backend through llm-content-safety."""
    cfg = GatewayConfig.model_validate(
        {
            "allow_anonymous": True,
            "workspaces": {"orders": {"display_name": "Orders"}, "payroll": {"display_name": "Payroll"}},
            "backends": {"payroll-be": {"url": "http://payroll.test", "workspace": "payroll"}},
            "apis": {
                "orders": {
                    "name": "orders",
                    "path": "orders",
                    "workspace": "orders",
                    "upstream_base_url": "http://orders.test",
                    "policies_xml": '<policies><inbound><llm-content-safety backend-id="payroll-be" /></inbound></policies>',
                    "operations": {"get": {"name": "get", "method": "GET", "url_template": "/"}},
                }
            },
        }
    )

    assert ("backend", "payroll-be") in policy_references(cfg.apis["orders"].policies_xml, cfg)
    with pytest.raises(ValueError, match="references backend payroll-be in workspace payroll"):
        validate_policy_config(cfg)
