"""The attributes a live APIM declares on each policy element, and the refusal of any other.

Recorded on 2026-12-15 (`tests/fixtures/azure_declared_attributes_2026-12-15.json`): Azure names the
policy even when the attribute is on a child element, and says so before it looks at anything else.

An element is keyed by its path inside its policy. One that is not here is not checked here: its own
parser does that, or Azure takes any attribute on it, as it does on `base`, `xsl-transform` and the
`proxy` of a `send-request`.
"""

from __future__ import annotations

from xml.etree.ElementTree import Element

from app.policy_values import undeclared_attribute

DECLARED: dict[str, frozenset[str]] = {
    "choose": frozenset({"id"}),
    "choose/when": frozenset({"condition"}),
    "choose/otherwise": frozenset(),
    "retry": frozenset({"id", "condition", "count", "interval", "max-interval", "delta", "first-fast-retry"}),
    "limit-concurrency": frozenset({"id", "key", "max-count"}),
    "wait": frozenset({"id", "for"}),
    "set-header": frozenset({"id", "name", "exists-action"}),
    "set-header/value": frozenset(),
    "set-variable": frozenset({"id", "name", "value"}),
    "set-query-parameter": frozenset({"id", "name", "exists-action"}),
    "set-query-parameter/value": frozenset(),
    "set-body": frozenset({"id", "template", "xsi-nil", "parse-date"}),
    "set-status": frozenset({"id", "code", "reason"}),
    "return-response": frozenset({"id", "response-variable-name"}),
    "mock-response": frozenset({"id", "status-code", "content-type", "index"}),
    "redirect-content-urls": frozenset({"id"}),
    "cors": frozenset({"id", "allow-credentials", "terminate-unmatched-request"}),
    "cors/allowed-origins": frozenset(),
    "cors/allowed-origins/origin": frozenset(),
    "cors/allowed-methods": frozenset({"preflight-result-max-age"}),
    "cors/allowed-methods/method": frozenset(),
    "cors/allowed-headers": frozenset(),
    "cors/allowed-headers/header": frozenset(),
    "cors/expose-headers": frozenset(),
    "cors/expose-headers/header": frozenset(),
    "set-backend-service": frozenset(
        {
            "id",
            "base-url",
            "backend-id",
            "sf-resolve-condition",
            "sf-service-instance-name",
            "sf-partition-key",
            "sf-listener-name",
            "sf-replica-type",
            "dapr-app-id",
            "dapr-method",
            "dapr-namespace",
        }
    ),
    "forward-request": frozenset(
        {
            "id",
            "timeout",
            "timeout-ms",
            "continue-timeout",
            "http-version",
            "follow-redirects",
            "buffer-request-body",
            "buffer-response",
            "fail-on-error-status-code",
        }
    ),
    "send-request": frozenset({"id", "mode", "response-variable-name", "timeout", "ignore-error", "buffer-response"}),
    "send-request/set-url": frozenset(),
    "send-one-way-request": frozenset({"id", "mode", "timeout"}),
    "cache-lookup-value": frozenset({"id", "key", "variable-name", "default-value", "caching-type"}),
    "cache-store-value": frozenset({"id", "key", "value", "duration", "caching-type"}),
    "cache-remove-value": frozenset({"id", "key", "caching-type", "fail-on-cache-removal-error"}),
    "cache-lookup/vary-by-header": frozenset(),
    "cache-lookup/vary-by-query-parameter": frozenset(),
    "authentication-basic": frozenset({"id", "username", "password"}),
    "authentication-certificate": frozenset({"id", "thumbprint", "certificate-id", "body", "password"}),
    "authentication-managed-identity": frozenset(
        {"id", "resource", "client-id", "output-token-variable-name", "ignore-error"}
    ),
    "ip-filter/address": frozenset(),
    "ip-filter/address-range": frozenset({"from", "to"}),
    "check-header/value": frozenset(),
    "validate-jwt": frozenset(
        {
            "id",
            "header-name",
            "query-parameter-name",
            "token-value",
            "failed-validation-httpcode",
            "failed-validation-error-message",
            "require-expiration-time",
            "require-scheme",
            "require-signed-tokens",
            "clock-skew",
            "output-token-variable-name",
        }
    ),
    # validate-connectivity was not tried on the live service; Microsoft's page declares it.
    "validate-jwt/openid-config": frozenset({"url", "validate-connectivity"}),
    "validate-jwt/issuer-signing-keys": frozenset(),
    "validate-jwt/issuer-signing-keys/key": frozenset({"id", "certificate-id", "n", "e"}),
    "validate-jwt/decryption-keys": frozenset(),
    "validate-jwt/decryption-keys/key": frozenset({"id", "certificate-id"}),
    "validate-jwt/audiences": frozenset(),
    "validate-jwt/audiences/audience": frozenset(),
    "validate-jwt/issuers": frozenset(),
    "validate-jwt/issuers/issuer": frozenset(),
    "validate-jwt/required-claims": frozenset(),
    "validate-jwt/required-claims/claim": frozenset({"name", "match", "separator"}),
    "validate-jwt/required-claims/claim/value": frozenset(),
    "validate-azure-ad-token": frozenset(
        {
            "id",
            "tenant-id",
            "header-name",
            "query-parameter-name",
            "token-value",
            "failed-validation-httpcode",
            "failed-validation-error-message",
            "require-scheme",
            "output-token-variable-name",
            "authentication-endpoint",
        }
    ),
    "validate-azure-ad-token/client-application-ids": frozenset(),
    "validate-azure-ad-token/client-application-ids/application-id": frozenset(),
    "validate-azure-ad-token/backend-application-ids": frozenset(),
    "validate-azure-ad-token/backend-application-ids/application-id": frozenset(),
    "validate-azure-ad-token/audiences": frozenset(),
    "validate-azure-ad-token/decryption-keys": frozenset(),
    "validate-azure-ad-token/decryption-keys/key": frozenset({"id", "certificate-id"}),
    "validate-azure-ad-token/audiences/audience": frozenset(),
    "validate-azure-ad-token/required-claims": frozenset(),
    "validate-azure-ad-token/required-claims/claim": frozenset({"name", "match", "separator"}),
    "validate-azure-ad-token/required-claims/claim/value": frozenset(),
    "validate-client-certificate": frozenset(
        {"id", "validate-revocation", "validate-trust", "validate-not-before", "validate-not-after", "ignore-error"}
    ),
    "validate-client-certificate/identities": frozenset(),
    "validate-client-certificate/identities/identity": frozenset(
        {
            "thumbprint",
            "serial-number",
            "common-name",
            "subject",
            "dns-name",
            "issuer-subject",
            "issuer-thumbprint",
            "issuer-certificate-id",
        }
    ),
    "llm-token-limit": frozenset(
        {
            "id",
            "counter-key",
            "tokens-per-minute",
            "token-quota",
            "token-quota-period",
            "estimate-prompt-tokens",
            "retry-after-header-name",
            "retry-after-variable-name",
            "remaining-quota-tokens-header-name",
            "remaining-quota-tokens-variable-name",
            "remaining-tokens-header-name",
            "remaining-tokens-variable-name",
            "tokens-consumed-header-name",
            "tokens-consumed-variable-name",
        }
    ),
    "azure-openai-token-limit": frozenset(
        {
            "id",
            "counter-key",
            "tokens-per-minute",
            "token-quota",
            "token-quota-period",
            "estimate-prompt-tokens",
            "retry-after-header-name",
            "retry-after-variable-name",
            "remaining-quota-tokens-header-name",
            "remaining-quota-tokens-variable-name",
            "remaining-tokens-header-name",
            "remaining-tokens-variable-name",
            "tokens-consumed-header-name",
            "tokens-consumed-variable-name",
        }
    ),
    "llm-emit-token-metric": frozenset({"id", "namespace", "name"}),
    "azure-openai-emit-token-metric": frozenset({"id", "namespace", "name"}),
    "llm-emit-token-metric/dimension": frozenset({"name", "value"}),
    "emit-metric": frozenset({"id", "name", "value", "namespace"}),
    "emit-metric/dimension": frozenset({"name", "value"}),
    "trace/message": frozenset(),
    "trace/metadata": frozenset({"name", "value"}),
    "log-to-eventhub": frozenset({"id", "logger-id", "partition-id", "partition-key"}),
    "send-service-bus-message/payload": frozenset(),
    "send-service-bus-message/message-properties": frozenset(),
    "send-service-bus-message/message-properties/message-property": frozenset({"name"}),
    "llm-content-safety/categories": frozenset({"output-type"}),
    "llm-content-safety/categories/category": frozenset({"name", "threshold"}),
    "llm-content-safety/blocklists": frozenset(),
    "llm-content-safety/blocklists/id": frozenset(),
    "llm-semantic-cache-lookup/vary-by": frozenset(),
    "send-service-bus-message": frozenset(
        {
            "id",
            "queue-name",
            "namespace",
            "client-id",
            "message-id",
            "session-id",
            "time-to-live",
            "response-variable-name",
            "ignore-error",
            "connection-string",
            "topic-name",
        }
    ),
    "set-method": frozenset({"id"}),
    "send-one-way-request/set-url": frozenset(),
    "azure-openai-emit-token-metric/dimension": frozenset({"name", "value"}),
}

# The other elements the gateway reads. Their attributes are checked by their own parser, or not at all.
_OTHERS = frozenset(
    {
        "base",
        "include-fragment",
        "rewrite-uri",
        "find-and-replace",
        "json-to-xml",
        "xml-to-json",
        "check-header",
        "ip-filter",
        "rate-limit",
        "rate-limit/api",
        "rate-limit/api/operation",
        "rate-limit-by-key",
        "quota",
        "quota/api",
        "quota/api/operation",
        "quota-by-key",
        "cache-lookup",
        "cache-store",
        "llm-content-safety",
        "llm-semantic-cache-lookup",
        "llm-semantic-cache-store",
        "azure-openai-semantic-cache-lookup",
        "azure-openai-semantic-cache-lookup/vary-by",
        "azure-openai-semantic-cache-store",
        "trace",
        "validate-content",
        "validate-content/content",
        "validate-content/content-type-map",
        "validate-content/content-type-map/type",
        "validate-headers",
        "validate-headers/header",
        "validate-parameters",
        "validate-parameters/headers",
        "validate-parameters/headers/parameter",
        "validate-parameters/query",
        "validate-parameters/query/parameter",
        "validate-parameters/path",
        "validate-parameters/path/parameter",
        "validate-status-code",
        "validate-status-code/status-code",
        "xsl-transform",
        "xsl-transform/parameter",
    }
)
# What a stylesheet holds is its own.
_STYLESHEETS = tuple(f"{{http://www.w3.org/1999/XSL/Transform}}{name}" for name in ("stylesheet", "transform"))

_CALLOUT_POLICIES = (
    "set-url",
    "set-method",
    "set-header",
    "set-body",
    "authentication-certificate",
    "authentication-managed-identity",
    "proxy",
)
# Policies that hold others which never reach the policy parser as elements of their own.
_HOLDS_POLICIES: dict[str, tuple[str, ...]] = {
    # `body` is the simulator's own, kept for policies written before it took set-body.
    "return-response": ("set-status", "set-header", "set-body", "body"),
    "send-request": _CALLOUT_POLICIES,
    "send-one-way-request": _CALLOUT_POLICIES,
}

# What these hold is content, or policies the parser meets on their own (a `wait` names its own).
OPEN = frozenset(
    {
        "choose/when",
        "choose/otherwise",
        "retry",
        "limit-concurrency",
        "wait",
        "set-body",
        "cross-domain",
    }
)


def undeclared_attribute_refusal(policy: Element) -> str | None:
    """Azure's refusal of the first undeclared attribute in one policy, or None."""
    return _refusal(policy, policy.tag, policy.tag)


def _refusal(element: Element, path: str, policy: str) -> str | None:
    declared = DECLARED.get(path)
    if declared is None and path != policy:
        return None  # content, or a policy the parser will meet on its own
    refusal = None if declared is None else undeclared_attribute(element, declared, policy)
    if refusal is not None:
        return refusal
    for child in element:
        inside = f"{path}/{child.tag}"
        nested = path in _HOLDS_POLICIES and inside not in DECLARED and child.tag in DECLARED
        refusal = _refusal(child, child.tag, child.tag) if nested else _refusal(child, inside, policy)
        if refusal is not None:
            return refusal
    return None


def _children() -> dict[str, tuple[str, ...]]:
    """The children each element takes: those with a path under it, and for most elements that is none."""
    paths = (*DECLARED, *sorted(_OTHERS))
    children: dict[str, tuple[str, ...]] = {path: () for path in paths if path not in OPEN}
    for path in paths:
        parent, _, child = path.rpartition("/")
        if parent:
            children[parent] = (*children[parent], child)
    children["xsl-transform"] += _STYLESHEETS
    return children | _HOLDS_POLICIES


CHILDREN = _children()


def undeclared_child_refusal(policy: Element) -> str | None:
    """The refusal of the first child element a policy does not declare, or None.

    Without it a misspelt `<required-claim>`, or a `check-header` written inside a `set-variable`, was
    left out in silence. The wording is a live gateway's for a `wait` (2026-12-12).
    """
    return _child_refusal(policy, policy.tag, policy.tag)


def _child_refusal(element: Element, path: str, policy: str) -> str | None:
    expected = CHILDREN.get(path)
    if expected is None:
        return None  # open, or not an element of ours: the parser refuses that
    for child in element:
        if child.tag not in expected:
            possible = f" List of possible elements expected: '{', '.join(expected)}'." if expected else ""
            return (
                f"Error in element '{policy}': "
                f"The element '{element.tag}' has invalid child element '{child.tag}'.{possible}"
            )
        inside = f"{path}/{child.tag}"
        nested = path in _HOLDS_POLICIES and inside not in CHILDREN
        refusal = _child_refusal(child, child.tag, child.tag) if nested else _child_refusal(child, inside, policy)
        if refusal is not None:
            return refusal
    return None
