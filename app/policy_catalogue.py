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

import re
from collections.abc import Container
from dataclasses import dataclass

ALL_SECTIONS = ("inbound", "backend", "outbound", "on-error")


@dataclass(frozen=True)
class PolicyElement:
    name: str
    # What a live service accepted on 2026-12-05 (tests/fixtures/azure_capture/placement.jsonl),
    # and the Usage section of the policy's Learn page where that could not be tried.
    sections: tuple[str, ...] = ALL_SECTIONS
    # Other spellings that parse to the same node (the older azure-openai-* names).
    aliases: tuple[str, ...] = ()
    once_per_section: bool = False
    # The docs list this policy's deliberate refusal as a predefined error, so it enters on-error.
    refusal_is_error: bool = False
    # The attribute that names a backend by ID.
    backend_attribute: str | None = None
    # The scopes that accept the element, from "global", "workspace", "product",
    # "api" and "operation"; None when no scope has been seen to refuse it.
    scopes: tuple[str, ...] | None = None


CATALOGUE: tuple[PolicyElement, ...] = (
    # Structure
    PolicyElement("base"),
    PolicyElement("choose"),
    PolicyElement("retry"),
    PolicyElement("limit-concurrency", refusal_is_error=True),
    PolicyElement("wait", sections=("inbound", "backend", "outbound", "on-error")),
    PolicyElement("include-fragment"),
    # Request and response shaping
    PolicyElement("set-header"),
    PolicyElement("set-variable"),
    PolicyElement("set-body"),
    PolicyElement("set-status"),
    PolicyElement("set-method"),
    PolicyElement("set-query-parameter"),
    PolicyElement("rewrite-uri", sections=("inbound", "backend")),
    PolicyElement("find-and-replace"),
    PolicyElement("redirect-content-urls", sections=("inbound", "outbound")),
    PolicyElement("xsl-transform", sections=("inbound", "outbound")),
    PolicyElement("xml-to-json"),
    PolicyElement("json-to-xml"),
    PolicyElement("return-response"),
    PolicyElement("mock-response", sections=("inbound", "outbound", "on-error")),
    # Access restriction
    PolicyElement("check-header", sections=("inbound",), refusal_is_error=True),
    PolicyElement("ip-filter", sections=("inbound",), refusal_is_error=True),
    PolicyElement("cors", sections=("inbound",), once_per_section=True),
    # A live gateway refuses it at API and operation scope (2026-12-05); the docs give global only.
    PolicyElement("cross-domain", sections=("inbound",), scopes=("global",)),
    PolicyElement(
        "rate-limit",
        sections=("inbound",),
        once_per_section=True,
        refusal_is_error=True,
        scopes=("product", "api", "operation"),
    ),
    PolicyElement("rate-limit-by-key", sections=("inbound",), refusal_is_error=True),
    # Refused at global, API and operation scope; product scope is from the docs.
    PolicyElement("quota", sections=("inbound",), once_per_section=True, refusal_is_error=True, scopes=("product",)),
    PolicyElement("quota-by-key", sections=("inbound",), refusal_is_error=True),
    PolicyElement("validate-jwt", sections=("inbound",), refusal_is_error=True),
    PolicyElement("validate-azure-ad-token", sections=("inbound",), refusal_is_error=True),
    PolicyElement("validate-client-certificate", sections=("inbound",), refusal_is_error=True),
    # Content validation
    PolicyElement("validate-content", sections=("inbound", "outbound", "on-error"), refusal_is_error=True),
    PolicyElement("validate-parameters", sections=("inbound",), once_per_section=True, refusal_is_error=True),
    PolicyElement("validate-headers", sections=("outbound", "on-error"), once_per_section=True, refusal_is_error=True),
    PolicyElement(
        "validate-status-code", sections=("outbound", "on-error"), once_per_section=True, refusal_is_error=True
    ),
    # Backend authentication and routing
    PolicyElement("authentication-basic", sections=("inbound",), once_per_section=True),
    PolicyElement("authentication-certificate", sections=("inbound",)),
    PolicyElement("authentication-managed-identity", sections=("inbound", "outbound", "on-error")),
    PolicyElement("set-backend-service", backend_attribute="backend-id"),
    PolicyElement("forward-request", sections=("backend",)),
    PolicyElement("send-request"),
    PolicyElement("send-one-way-request"),
    # Caching
    PolicyElement("cache-lookup", sections=("inbound",), once_per_section=True),
    PolicyElement("cache-store", sections=("outbound",), once_per_section=True),
    PolicyElement("cache-lookup-value"),
    PolicyElement("cache-store-value"),
    PolicyElement("cache-remove-value"),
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
    PolicyElement("emit-metric", sections=("inbound", "outbound", "on-error")),
    PolicyElement("trace"),
    PolicyElement("log-to-eventhub"),
    PolicyElement("send-service-bus-message", sections=("inbound", "outbound", "on-error")),
)

_TAG = re.compile(r"<(/?)([A-Za-z][\w.-]*)")
_NOT_IN_SCOPE = "Policy is not allowed in the specified scope"
_NOT_IN_SECTION = "Policy is not allowed in this section"
_ONCE = "Only one policy statement of this type is allowed per section"
_CACHE_PAIR = "There has to be one-to-one correspondence between cache-lookup and cache-store statements."
_ONE_BACKEND_POLICY = "backend section allows only one policy to be specified"
_SCHEMA_ID = re.compile(r"""[^<]*?\sschema-id\s*=\s*(["'])([^<]*?)\1""")
_NOT_MARKUP = re.compile(r"<!--.*?-->|<!\[CDATA\[.*?\]\]>", re.S)
_BY_TAG: dict[str, PolicyElement] = {tag: element for element in CATALOGUE for tag in (element.name, *element.aliases)}


def policy_element(tag: str) -> PolicyElement | None:
    """The catalogue row for an element tag in any spelling, or None when it is not implemented."""
    return _BY_TAG.get(tag)


@dataclass(frozen=True)
class _Placed:
    tag: str
    element: PolicyElement
    section: str
    position: int


def _refusal(xml: str, tag: str, position: int, reason: str) -> str:
    """Azure's wording; the position is that of the element's name, counted from one."""
    before = xml[:position]
    line, column = before.count("\n") + 1, len(before) - (before.rfind("\n") + 1) + 1
    return f"Error in element '{tag}' on line {line}, column {column}: {reason}"


def _without_text(xml: str) -> str:
    """Comments and CDATA blanked out, every position kept, so only real elements are seen."""
    return _NOT_MARKUP.sub(lambda section: re.sub(r"[^\n]", " ", section.group()), xml)


def _placed(xml: str) -> tuple[list[_Placed], dict[str, int]]:
    """Each catalogued element with the section it is in, and where each section's name is."""
    placed: list[_Placed] = []
    sections: dict[str, int] = {}
    current = None
    for match in _TAG.finditer(xml):
        closing, tag = match.group(1), match.group(2)
        if tag in ALL_SECTIONS:
            empty = xml[match.end() :].lstrip().startswith("/>")
            current = None if closing or empty else tag
            if not closing:
                sections.setdefault(tag, match.start(2))
        elif not closing and current is not None and tag in _BY_TAG:
            placed.append(_Placed(tag, _BY_TAG[tag], current, match.start(2)))
    return placed, sections


def _unpaired_cache(placed: list[_Placed]) -> _Placed | None:
    lookups = [item for item in placed if item.element.name == "cache-lookup"]
    stores = [item for item in placed if item.element.name == "cache-store"]
    return None if len(lookups) == len(stores) else (lookups or stores)[0]


def _repeated(placed: list[_Placed]) -> _Placed | None:
    seen: dict[tuple[str, str], _Placed] = {}
    for item in placed:
        first = seen.setdefault((item.element.name, item.section), item)
        if first is not item and item.element.once_per_section:
            return first
    return None


def scope_refusal(xml: str, scope: str) -> str | None:
    """Azure's refusal of the first element this scope does not accept, or None."""
    xml = _without_text(xml)
    for item in _placed(xml)[0]:
        if item.element.scopes is not None and scope not in item.element.scopes:
            return _refusal(xml, item.tag, item.position, _NOT_IN_SCOPE)
    return None


def section_refusal(xml: str) -> str | None:
    """Azure's refusal of a document for where an element is in it, or None.

    In the order a live service was seen to report them: an element in a
    section that does not allow it, one repeated in a section that takes it
    once, and a cache-lookup without its cache-store.
    """
    xml = _without_text(xml)
    placed, _sections = _placed(xml)
    misplaced = next((item for item in placed if item.section not in item.element.sections), None)
    for item, reason in (
        (misplaced, _NOT_IN_SECTION),
        (_repeated(placed), _ONCE),
        (_unpaired_cache(placed), _CACHE_PAIR),
    ):
        if item is not None:
            return _refusal(xml, item.tag, item.position, reason)
    return None


def schema_refusal(xml: str, schemas: Container[str]) -> str | None:
    """Azure's refusal of a validate-content that names a schema the service does not have, or None.

    An ID known only at run time, from a named value or an expression, is left alone.
    """
    xml = _without_text(xml)
    validating = 0
    for match in _TAG.finditer(xml):
        if match.group(1):
            continue
        if match.group(2) == "validate-content":
            validating = match.start(2)
        elif match.group(2) == "content" and validating:
            named = _SCHEMA_ID.match(xml, match.end())
            schema_id = named.group(2).strip() if named else ""
            if schema_id and not schema_id.startswith("@") and "{{" not in schema_id and schema_id not in schemas:
                reason = f"The schema {schema_id} does not exist."
                return _refusal(xml, "validate-content", validating, reason)
    return None


_CORS = re.compile(r"<(cors)\b([^>]*)>(.*?)</cors>", re.DOTALL)
_ALLOW_CREDENTIALS = re.compile(r"""\ballow-credentials\s*=\s*(["'])\s*true\s*\1""", re.IGNORECASE)
_ANY_ORIGIN = re.compile(r"<origin>\s*\*\s*</origin>")


def cors_refusal(xml: str) -> str | None:
    """Azure's refusal of a cors policy that allows credentials from any origin, or None."""
    xml = _without_text(xml)
    for match in _CORS.finditer(xml):
        if _ALLOW_CREDENTIALS.search(match.group(2)) and _ANY_ORIGIN.search(match.group(3)):
            reason = "Unbounded list of origins ('*') cannot be used on a resource that supports credentials."
            return _refusal(xml, "cors", match.start(1), reason)
    return None


def crowded_backend_refusal(xml: str) -> str:
    """Azure's refusal of a backend section that holds more than one policy."""
    xml = _without_text(xml)
    placed, sections = _placed(xml)
    # A live service reported no position when the section included a fragment.
    if any(item.section == "backend" and item.element.name == "include-fragment" for item in placed):
        return f"Error in element 'backend' on line 0, column 0: {_ONE_BACKEND_POLICY}"
    return _refusal(xml, "backend", sections.get("backend", 0), _ONE_BACKEND_POLICY)


def backend_attribute(tag: str) -> str | None:
    """The attribute of this element that names a backend by ID, if it has one."""
    element = _BY_TAG.get(tag)
    return element.backend_attribute if element is not None else None
