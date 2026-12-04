"""The policy elements the gateway implements, one row each.

A row states what the rest of the gateway needs to know about an element
without parsing it: which sections allow it, its alternative spellings,
whether it may appear once per section, whether its refusal counts as a policy
error, and which attribute names a backend. The parser, on-error handling,
reference checks and the compat report all read this table.

Adding an element is a row here plus its parser. The parser rejects an element
with no row, and `tests/test_policy_catalogue.py` rejects a row with no parser.

This module imports nothing from the gateway, so anything can import it.
"""

from __future__ import annotations

from dataclasses import dataclass

ALL_SECTIONS = ("inbound", "backend", "outbound", "on-error")


@dataclass(frozen=True)
class PolicyElement:
    name: str
    # From the Usage section of each policy's Learn page, e.g.
    # https://learn.microsoft.com/en-us/azure/api-management/validate-status-code-policy
    sections: tuple[str, ...] = ALL_SECTIONS
    # Other spellings that parse to the same node (the older azure-openai-* names).
    aliases: tuple[str, ...] = ()
    once_per_section: bool = False
    # The docs list this policy's deliberate refusal as a predefined error, so it enters on-error.
    refusal_is_error: bool = False
    # The attribute that names a backend by ID.
    backend_attribute: str | None = None


CATALOGUE: tuple[PolicyElement, ...] = (
    # Structure
    PolicyElement("base"),
    PolicyElement("choose"),
    PolicyElement("retry"),
    PolicyElement("include-fragment"),
    # Request and response shaping
    PolicyElement("set-header"),
    PolicyElement("set-variable"),
    PolicyElement("set-body"),
    PolicyElement("set-status"),
    PolicyElement("set-method", sections=("inbound", "on-error")),
    PolicyElement("set-query-parameter", sections=("inbound", "backend")),
    PolicyElement("rewrite-uri", sections=("inbound",)),
    PolicyElement("find-and-replace"),
    PolicyElement("xml-to-json", sections=("inbound", "outbound", "on-error")),
    PolicyElement("json-to-xml", sections=("inbound", "outbound", "on-error")),
    PolicyElement("return-response"),
    PolicyElement("mock-response", sections=("inbound", "outbound", "on-error")),
    # Access restriction
    PolicyElement("check-header", sections=("inbound",), refusal_is_error=True),
    PolicyElement("ip-filter", sections=("inbound",), refusal_is_error=True),
    PolicyElement("cors", sections=("inbound",), once_per_section=True),
    PolicyElement("cross-domain", sections=("inbound",)),
    PolicyElement("rate-limit", sections=("inbound",), once_per_section=True, refusal_is_error=True),
    PolicyElement("rate-limit-by-key", sections=("inbound",), refusal_is_error=True),
    PolicyElement("quota", sections=("inbound",), once_per_section=True, refusal_is_error=True),
    PolicyElement("quota-by-key", sections=("inbound",), refusal_is_error=True),
    PolicyElement("validate-jwt", sections=("inbound",), refusal_is_error=True),
    PolicyElement("validate-azure-ad-token", sections=("inbound",)),
    PolicyElement("validate-client-certificate", sections=("inbound",)),
    # Content validation
    PolicyElement("validate-content", sections=("inbound", "outbound", "on-error"), refusal_is_error=True),
    PolicyElement("validate-parameters", sections=("inbound",), once_per_section=True, refusal_is_error=True),
    PolicyElement("validate-headers", refusal_is_error=True),
    PolicyElement(
        "validate-status-code", sections=("outbound", "on-error"), once_per_section=True, refusal_is_error=True
    ),
    # Backend authentication and routing
    PolicyElement("authentication-basic"),
    PolicyElement("authentication-certificate"),
    PolicyElement("authentication-managed-identity"),
    PolicyElement("set-backend-service", sections=("inbound", "backend"), backend_attribute="backend-id"),
    PolicyElement("forward-request", sections=("backend",)),
    PolicyElement("send-request"),
    PolicyElement("send-one-way-request"),
    # Caching
    PolicyElement("cache-lookup", sections=("inbound",), once_per_section=True),
    PolicyElement("cache-store", sections=("outbound",)),
    PolicyElement("cache-lookup-value", once_per_section=True),
    PolicyElement("cache-store-value", once_per_section=True),
    PolicyElement("cache-remove-value", sections=("inbound", "backend", "outbound")),
    # AI gateway
    PolicyElement(
        "llm-token-limit", sections=("inbound",), aliases=("azure-openai-token-limit",), refusal_is_error=True
    ),
    PolicyElement("llm-emit-token-metric", sections=("inbound",), aliases=("azure-openai-emit-token-metric",)),
    # Not in the docs' error table; a live gateway ran on-error with Reason ContentSafetyPolicyViolated (2026-12-04).
    PolicyElement(
        "llm-content-safety",
        sections=("inbound", "outbound"),
        refusal_is_error=True,
        backend_attribute="backend-id",
    ),
    PolicyElement(
        "llm-semantic-cache-lookup",
        sections=("inbound",),
        aliases=("azure-openai-semantic-cache-lookup",),
        once_per_section=True,
        backend_attribute="embeddings-backend-id",
    ),
    PolicyElement(
        "llm-semantic-cache-store",
        sections=("outbound",),
        aliases=("azure-openai-semantic-cache-store",),
        once_per_section=True,
    ),
    # Logging and messaging
    PolicyElement("emit-metric"),
    PolicyElement("trace"),
    PolicyElement("log-to-eventhub"),
    PolicyElement("send-service-bus-message", sections=("inbound", "outbound", "on-error")),
)

_BY_TAG: dict[str, PolicyElement] = {tag: element for element in CATALOGUE for tag in (element.name, *element.aliases)}


def policy_element(tag: str) -> PolicyElement | None:
    """The catalogue row for an element tag in any spelling, or None when it is not implemented."""
    return _BY_TAG.get(tag)


def backend_attribute(tag: str) -> str | None:
    """The attribute of this element that names a backend by ID, if it has one."""
    element = _BY_TAG.get(tag)
    return element.backend_attribute if element is not None else None
