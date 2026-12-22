"""Record what a live APIM does, so the simulator can be matched to it later.

    capture.py traces <out-dir>      # one operation per scenario: response and listTrace
    capture.py placement <out-dir>   # every element at each scope and section: accepted or the refusal
    capture.py backend-section <out-dir>  # only the backend column of that matrix, and paired cache policies
    capture.py product-placement <out-dir>  # the whole matrix again at product scope

Needs the environment `azure_target.py` describes. Output is JSON lines, raw:
it names the service and its addresses, so scrub it before it goes anywhere
public. `traces` leaves the service-wide policy alone; `placement` replaces it
for a moment at a time and puts the original back after each attempt.
"""

from __future__ import annotations

import base64
import json
import os
import sys
import time
from pathlib import Path

import jwt
from azure_target import DEBUG_API_VERSION, LiveClient

BACKEND = os.environ["AZURE_APIM_BACKEND_URL"].rstrip("/") + "/api"
DEAD = BACKEND.rsplit(":", 1)[0] + ":1"
API = "capture-policies"
PLACEMENT_API = "capture-placement"
SIGNING_KEY = "local-guide-signing-key-at-least-32-bytes"
KEY64 = base64.b64encode(SIGNING_KEY.encode()).decode()
JSON_BODY = '{"text":"initial","n":1}'
REFUSED = (400, 403, 404, 409, 422)

LAST_ERROR = (
    '@(new JObject(new JProperty("Source", context.LastError.Source), new JProperty("Reason", context.LastError.Reason), '
    'new JProperty("Message", context.LastError.Message), new JProperty("Scope", context.LastError.Scope), '
    'new JProperty("Section", context.LastError.Section), new JProperty("Path", context.LastError.Path), '
    'new JProperty("PolicyId", context.LastError.PolicyId), new JProperty("Status", context.Response.StatusCode)).ToString())'
)
# A caller that sends X-Dump gets LastError as the body; without it, the service's own reply.
API_POLICY = (
    "<policies><inbound><base /></inbound><backend><base /></backend><outbound><base /></outbound><on-error><base />"
    '<choose><when condition=\'@(context.Request.Headers.GetValueOrDefault("X-Dump","") == "1")\'>'
    f"<set-body>{LAST_ERROR}</set-body></when></choose></on-error></policies>"
)


def token(**claims) -> str:
    return jwt.encode({"sub": "capture", **claims}, SIGNING_KEY, algorithm="HS256")


def bearer(**claims) -> dict:
    return {"Authorization": "Bearer " + token(**claims)}


JWT = (
    '<validate-jwt header-name="Authorization" failed-validation-httpcode="401" '
    'failed-validation-error-message="Unauthorized" require-scheme="Bearer">'
    f"<issuer-signing-keys><key>{KEY64}</key></issuer-signing-keys></validate-jwt>"
)
SIDE_CALL = (
    '<{tag} mode="new"{more} timeout="5"><set-url>{url}</set-url><set-method>POST</set-method>'
    "<set-body>side</set-body></{tag}>"
)
CALL = {"method": "POST", "body": JSON_BODY, "headers": {"Content-Type": "application/json"}}


def call(**changes) -> dict:
    merged = {**CALL, **changes}
    merged["headers"] = {**CALL["headers"], **changes.get("headers", {})}
    return merged


# name: element, section, xml, optional calls (default one plain call), optional
# path suffix, method. `errors` marks a scenario whose calls are repeated with X-Dump.
SCENARIOS: list[dict] = [
    {
        "name": "choose",
        "element": "choose",
        "section": "inbound",
        "xml": '<choose><when condition=\'@(context.Request.Method == "POST")\'><set-header name="X-Chosen" exists-action="override"><value>when</value></set-header></when><otherwise><set-header name="X-Chosen" exists-action="override"><value>otherwise</value></set-header></otherwise></choose>',
    },
    {
        "name": "retry",
        "element": "retry",
        "section": "backend",
        "replace_base": True,
        "suffix": "/fail",
        "xml": '<retry condition="@(context.Response.StatusCode == 503)" count="2" interval="1" first-fast-retry="true"><forward-request buffer-request-body="true" /></retry>',
    },
    {
        "name": "include-fragment",
        "element": "include-fragment",
        "section": "inbound",
        "xml": '<include-fragment fragment-id="capture-fragment" />',
    },
    {
        "name": "set-header",
        "element": "set-header",
        "section": "inbound",
        "xml": '<set-header name="X-One" exists-action="override"><value>one</value></set-header><set-header name="X-Two" exists-action="append"><value>a</value><value>b</value></set-header><set-header name="X-Skip" exists-action="skip"><value>kept</value></set-header><set-header name="Accept" exists-action="delete" />',
        "calls": [call(headers={"X-Skip": "sent", "X-Two": "sent"})],
    },
    {
        "name": "set-header-outbound",
        "element": "set-header",
        "section": "outbound",
        "xml": '<set-header name="X-Out" exists-action="override"><value>@(context.Response.StatusCode.ToString())</value></set-header><set-header name="Content-Type" exists-action="delete" />',
    },
    {
        "name": "set-variable",
        "element": "set-variable",
        "section": "inbound",
        "xml": '<set-variable name="text" value="plain" /><set-variable name="number" value="@(40 + 2)" /><set-variable name="flag" value=\'@(context.Request.Method == "POST")\' /><set-variable name="body" value="@(context.Request.Body.As<JObject>(true))" />',
    },
    {"name": "set-body", "element": "set-body", "section": "inbound", "xml": "<set-body>replaced</set-body>"},
    {
        "name": "set-body-expression",
        "element": "set-body",
        "section": "outbound",
        "xml": '<set-body>@{ var body = context.Response.Body.As<JObject>(); body["added"] = true; return body.ToString(); }</set-body>',
    },
    {
        "name": "set-body-liquid",
        "element": "set-body",
        "section": "inbound",
        "xml": '<set-body template="liquid">{"wrapped":"{{body.text}}"}</set-body>',
    },
    {
        "name": "set-status",
        "element": "set-status",
        "section": "outbound",
        "xml": '<set-status code="202" reason="Captured" />',
    },
    {"name": "set-method", "element": "set-method", "section": "inbound", "xml": "<set-method>PUT</set-method>"},
    {
        "name": "set-query-parameter",
        "element": "set-query-parameter",
        "section": "inbound",
        "xml": '<set-query-parameter name="added" exists-action="override"><value>1</value></set-query-parameter><set-query-parameter name="gone" exists-action="delete" />',
        "calls": [call(query="?gone=1&kept=2")],
    },
    {
        "name": "rewrite-uri",
        "element": "rewrite-uri",
        "section": "inbound",
        "xml": '<rewrite-uri template="/echo/rewritten" copy-unmatched-params="true" />',
        "calls": [call(query="?kept=2")],
    },
    {
        "name": "find-and-replace",
        "element": "find-and-replace",
        "section": "inbound",
        "xml": '<find-and-replace from="initial" to="changed" />',
    },
    {
        "name": "find-and-replace-outbound",
        "element": "find-and-replace",
        "section": "outbound",
        "xml": '<find-and-replace from="initial" to="changed" />',
    },
    {
        "name": "json-to-xml",
        "element": "json-to-xml",
        "section": "inbound",
        "xml": '<json-to-xml apply="always" consider-accept-header="false" />',
        "calls": [call(), call(body="{not json")],
        "errors": True,
    },
    {
        "name": "json-to-xml-outbound",
        "element": "json-to-xml",
        "section": "outbound",
        "xml": '<json-to-xml apply="always" consider-accept-header="false" parse-date="false" />',
    },
    {
        "name": "xml-to-json",
        "element": "xml-to-json",
        "section": "inbound",
        "xml": '<xml-to-json kind="direct" apply="always" consider-accept-header="false" />',
        "calls": [
            call(body='<order id="7"><item>one</item><item>two</item></order>', headers={"Content-Type": "text/xml"}),
            call(body="<order><item>", headers={"Content-Type": "text/xml"}),
        ],
        "errors": True,
    },
    {
        "name": "return-response",
        "element": "return-response",
        "section": "inbound",
        "xml": '<return-response><set-status code="418" reason="Teapot" /><set-header name="X-Returned" exists-action="override"><value>yes</value></set-header><set-body>returned</set-body></return-response>',
    },
    {
        "name": "return-response-outbound",
        "element": "return-response",
        "section": "outbound",
        "xml": '<return-response><set-status code="200" reason="OK" /><set-body>@(context.Response.StatusCode.ToString())</set-body></return-response>',
    },
    {
        "name": "mock-response",
        "element": "mock-response",
        "section": "inbound",
        "xml": '<mock-response status-code="200" content-type="application/json" />',
    },
    {
        "name": "check-header",
        "element": "check-header",
        "section": "inbound",
        "xml": '<check-header name="X-Required" failed-check-httpcode="401" failed-check-error-message="Missing header" ignore-case="true"><value>yes</value></check-header>',
        "calls": [call(headers={"X-Required": "YES"}), call(), call(headers={"X-Required": "no"})],
        "errors": True,
    },
    {
        "name": "ip-filter-allowed",
        "element": "ip-filter",
        "section": "inbound",
        "xml": '<ip-filter action="forbid"><address>203.0.113.9</address><address-range from="198.51.100.1" to="198.51.100.9" /></ip-filter>',
    },
    {
        "name": "ip-filter-denied",
        "element": "ip-filter",
        "section": "inbound",
        "xml": '<ip-filter action="allow"><address>203.0.113.9</address></ip-filter>',
        "errors": True,
    },
    {
        "name": "cors",
        "element": "cors",
        "section": "inbound",
        "xml": '<cors allow-credentials="false"><allowed-origins><origin>https://app.example.invalid</origin></allowed-origins><allowed-methods preflight-result-max-age="300"><method>POST</method></allowed-methods><allowed-headers><header>content-type</header></allowed-headers><expose-headers><header>x-exposed</header></expose-headers></cors>',
        "calls": [
            call(headers={"Origin": "https://app.example.invalid"}),
            call(headers={"Origin": "https://other.example.invalid"}),
            call(),
            call(
                method="OPTIONS",
                body="",
                headers={
                    "Origin": "https://app.example.invalid",
                    "Access-Control-Request-Method": "POST",
                    "Access-Control-Request-Headers": "content-type",
                },
            ),
            call(
                method="OPTIONS",
                body="",
                headers={"Origin": "https://other.example.invalid", "Access-Control-Request-Method": "POST"},
            ),
            call(
                method="OPTIONS",
                body="",
                headers={"Origin": "https://app.example.invalid", "Access-Control-Request-Method": "DELETE"},
            ),
        ],
    },
    {
        "name": "rate-limit",
        "element": "rate-limit",
        "section": "inbound",
        "xml": '<rate-limit calls="1" renewal-period="60" remaining-calls-header-name="X-Remaining" total-calls-header-name="X-Total" retry-after-header-name="X-Retry" />',
        "calls": [call(), call()],
        "errors": True,
    },
    {
        "name": "rate-limit-by-key",
        "element": "rate-limit-by-key",
        "section": "inbound",
        "xml": '<rate-limit-by-key calls="1" renewal-period="60" counter-key="capture" remaining-calls-header-name="X-Remaining" total-calls-header-name="X-Total" />',
        "calls": [call(), call()],
        "errors": True,
    },
    {
        "name": "quota",
        "element": "quota",
        "section": "inbound",
        "xml": '<quota calls="1" renewal-period="3600" />',
        "calls": [call(), call()],
        "errors": True,
    },
    {
        "name": "quota-by-key",
        "element": "quota-by-key",
        "section": "inbound",
        "xml": '<quota-by-key calls="1" renewal-period="3600" counter-key="capture" />',
        "calls": [call(), call()],
        "errors": True,
    },
    {
        "name": "validate-jwt",
        "element": "validate-jwt",
        "section": "inbound",
        "xml": JWT,
        "calls": "jwt",
        "errors": True,
    },
    {
        "name": "validate-jwt-claims",
        "element": "validate-jwt",
        "section": "inbound",
        "xml": JWT.replace(
            "</validate-jwt>",
            '<audiences><audience>capture-audience</audience></audiences><issuers><issuer>capture-issuer</issuer></issuers><required-claims><claim name="role" match="any"><value>admin</value></claim></required-claims></validate-jwt>',
        ).replace("<validate-jwt ", '<validate-jwt output-token-variable-name="jwt" require-expiration-time="true" '),
        "calls": "jwt-claims",
        "errors": True,
    },
    {
        "name": "validate-azure-ad-token",
        "element": "validate-azure-ad-token",
        "section": "inbound",
        "xml": '<validate-azure-ad-token tenant-id="00000000-0000-0000-0000-000000000000"><client-application-ids><application-id>00000000-0000-0000-0000-000000000001</application-id></client-application-ids></validate-azure-ad-token>',
        "errors": True,
    },
    {
        "name": "validate-client-certificate",
        "element": "validate-client-certificate",
        "section": "inbound",
        "xml": '<validate-client-certificate validate-revocation="false" validate-trust="false" validate-not-before="true" validate-not-after="true" ignore-error="false"><identities><identity thumbprint="0000000000000000000000000000000000000000" /></identities></validate-client-certificate>',
        "errors": True,
    },
    {
        "name": "validate-content",
        "element": "validate-content",
        "section": "inbound",
        "xml": '<validate-content unspecified-content-type-action="prevent" max-size="100" size-exceeded-action="prevent" errors-variable-name="contentErrors"><content type="application/json" validate-as="json" action="prevent" /></validate-content>',
        "calls": [
            call(),
            call(body='{"text":"' + "x" * 200 + '"}'),
            call(body="{not json"),
            call(body="plain", headers={"Content-Type": "text/plain"}),
        ],
        "errors": True,
    },
    {
        "name": "validate-parameters",
        "element": "validate-parameters",
        "section": "inbound",
        "xml": '<validate-parameters specified-parameter-action="prevent" unspecified-parameter-action="prevent" errors-variable-name="parameterErrors" />',
        "calls": [call(), call(query="?unknown=1"), call(headers={"X-Unknown": "1"})],
        "errors": True,
    },
    {
        "name": "validate-headers",
        "element": "validate-headers",
        "section": "outbound",
        "xml": '<validate-headers specified-header-action="ignore" unspecified-header-action="prevent" errors-variable-name="headerErrors" />',
        "errors": True,
    },
    {
        "name": "validate-status-code",
        "element": "validate-status-code",
        "section": "outbound",
        "xml": '<validate-status-code unspecified-status-code-action="prevent" errors-variable-name="statusErrors" />',
        "errors": True,
    },
    {
        "name": "authentication-basic",
        "element": "authentication-basic",
        "section": "inbound",
        "xml": '<authentication-basic username="capture" password="not-a-secret" />',
    },
    {
        "name": "authentication-certificate",
        "element": "authentication-certificate",
        "section": "inbound",
        "xml": '<authentication-certificate thumbprint="0000000000000000000000000000000000000000" />',
        "errors": True,
    },
    {
        "name": "authentication-managed-identity",
        "element": "authentication-managed-identity",
        "section": "inbound",
        # The token stays in a variable: it must not reach the echo backend or this record.
        "xml": '<authentication-managed-identity resource="https://management.azure.com/" output-token-variable-name="msi" ignore-error="false" />',
        "errors": True,
    },
    {
        "name": "set-backend-service-url",
        "element": "set-backend-service",
        "section": "inbound",
        "xml": f'<set-backend-service base-url="{BACKEND}/moved" />',
    },
    {
        "name": "set-backend-service-id",
        "element": "set-backend-service",
        "section": "inbound",
        "xml": '<set-backend-service backend-id="capture-backend" />',
    },
    {
        "name": "forward-request",
        "element": "forward-request",
        "section": "backend",
        "replace_base": True,
        "xml": '<forward-request timeout="10" follow-redirects="false" buffer-request-body="true" />',
    },
    {
        "name": "backend-503",
        "element": "forward-request",
        "section": "backend",
        "replace_base": True,
        "suffix": "/fail",
        "xml": "<forward-request />",
    },
    {
        "name": "backend-refused",
        "element": "set-backend-service",
        "section": "inbound",
        "xml": f'<set-backend-service base-url="{DEAD}" />',
        "errors": True,
    },
    {
        "name": "backend-timeout",
        "element": "forward-request",
        "section": "backend",
        "replace_base": True,
        "inbound": '<set-backend-service base-url="http://10.255.255.1" />',
        "xml": '<forward-request timeout="3" />',
        "errors": True,
    },
    {
        "name": "backend-unknown-host",
        "element": "set-backend-service",
        "section": "inbound",
        "xml": '<set-backend-service base-url="http://no-such-host.invalid" />',
        "errors": True,
    },
    {
        "name": "send-request",
        "element": "send-request",
        "section": "inbound",
        "xml": SIDE_CALL.format(
            tag="send-request", more=' response-variable-name="side" ignore-error="true"', url=BACKEND + "/side"
        )
        + '<set-header name="X-Side-Status" exists-action="override"><value>@(((IResponse)context.Variables["side"]).StatusCode.ToString())</value></set-header>',
    },
    {
        "name": "send-request-failure",
        "element": "send-request",
        "section": "inbound",
        "xml": SIDE_CALL.format(
            tag="send-request", more=' response-variable-name="side" ignore-error="false"', url=DEAD + "/side"
        ),
        "errors": True,
    },
    {
        "name": "send-request-ignored-failure",
        "element": "send-request",
        "section": "inbound",
        "xml": SIDE_CALL.format(
            tag="send-request", more=' response-variable-name="side" ignore-error="true"', url=DEAD + "/side"
        )
        + '<set-header name="X-Side-Null" exists-action="override"><value>@((context.Variables["side"] == null).ToString())</value></set-header>',
    },
    {
        "name": "send-one-way-request",
        "element": "send-one-way-request",
        "section": "inbound",
        "xml": SIDE_CALL.format(tag="send-one-way-request", more="", url=BACKEND + "/one-way"),
    },
    {
        "name": "cache",
        "element": "cache-lookup",
        "section": "inbound",
        "method": "GET",
        "xml": '<cache-lookup vary-by-developer="false" vary-by-developer-groups="false" downstream-caching-type="none" />',
        "outbound": '<cache-store duration="60" />',
        "calls": [call(method="GET", body=""), call(method="GET", body="")],
    },
    {
        "name": "cache-store",
        "element": "cache-store",
        "section": "outbound",
        "method": "GET",
        "xml": '<cache-store duration="60" />',
        "calls": [call(method="GET", body="")],
    },
    {
        "name": "cache-value",
        "element": "cache-store-value",
        "section": "inbound",
        "xml": '<cache-lookup-value key="capture-key" variable-name="before" default-value="none" /><cache-store-value key="capture-key" value="stored" duration="60" /><cache-lookup-value key="capture-key" variable-name="after" /><cache-remove-value key="capture-key" /><set-header name="X-Before" exists-action="override"><value>@((string)context.Variables["before"])</value></set-header><set-header name="X-After" exists-action="override"><value>@((string)context.Variables["after"])</value></set-header>',
    },
    {
        "name": "cache-lookup-value",
        "element": "cache-lookup-value",
        "section": "inbound",
        "xml": '<cache-lookup-value key="capture-absent" variable-name="absent" />',
    },
    {
        "name": "cache-remove-value",
        "element": "cache-remove-value",
        "section": "inbound",
        "xml": '<cache-remove-value key="capture-absent" />',
    },
    {
        "name": "llm-token-limit",
        "element": "llm-token-limit",
        "section": "inbound",
        "xml": '<llm-token-limit counter-key="capture" tokens-per-minute="100" estimate-prompt-tokens="true" />',
        "errors": True,
    },
    {
        "name": "llm-emit-token-metric",
        "element": "llm-emit-token-metric",
        "section": "inbound",
        "xml": '<llm-emit-token-metric namespace="capture"><dimension name="API ID" /></llm-emit-token-metric>',
    },
    {
        "name": "llm-content-safety",
        "element": "llm-content-safety",
        "section": "inbound",
        "xml": '<llm-content-safety backend-id="capture-backend" shield-prompt="false"><categories output-type="FourSeverityLevels"><category name="Hate" threshold="4" /></categories></llm-content-safety>',
        "errors": True,
    },
    {
        "name": "llm-semantic-cache-lookup",
        "element": "llm-semantic-cache-lookup",
        "section": "inbound",
        "xml": '<llm-semantic-cache-lookup score-threshold="0.05" embeddings-backend-id="capture-backend" embeddings-backend-auth="system-assigned" />',
        "errors": True,
    },
    {
        "name": "llm-semantic-cache-store",
        "element": "llm-semantic-cache-store",
        "section": "outbound",
        "xml": '<llm-semantic-cache-store duration="60" />',
        "errors": True,
    },
    {
        "name": "emit-metric",
        "element": "emit-metric",
        "section": "inbound",
        "xml": '<emit-metric name="capture" value="1" namespace="capture"><dimension name="API ID" /></emit-metric>',
    },
    {
        "name": "trace",
        "element": "trace",
        "section": "inbound",
        "xml": '<trace source="capture" severity="information"><message>@("captured " + context.Request.Method)</message><metadata name="key" value="value" /></trace>',
    },
    {
        "name": "log-to-eventhub",
        "element": "log-to-eventhub",
        "section": "inbound",
        "xml": '<log-to-eventhub logger-id="capture-logger">captured</log-to-eventhub>',
    },
    {
        "name": "send-service-bus-message",
        "element": "send-service-bus-message",
        "section": "inbound",
        "xml": '<send-service-bus-message queue-name="orders" namespace="capture.servicebus.windows.net"><payload>captured</payload></send-service-bus-message>',
        "errors": True,
    },
    {
        "name": "cross-domain",
        "element": "cross-domain",
        "section": "inbound",
        "xml": '<cross-domain><cross-domain-policy><allow-access-from domain="example.invalid" /></cross-domain-policy></cross-domain>',
    },
    # Failures that are not one element's refusal.
    {
        "name": "expression-throws",
        "element": "set-header",
        "section": "inbound",
        "xml": '<set-header name="X-Throws" exists-action="override"><value>@{ string missing = null; return missing.Length.ToString(); }</value></set-header>',
        "errors": True,
    },
    {
        "name": "expression-throws-outbound",
        "element": "set-header",
        "section": "outbound",
        "xml": '<set-header name="X-Throws" exists-action="override"><value>@(int.Parse("not a number").ToString())</value></set-header>',
        "errors": True,
    },
    {
        "name": "condition-throws",
        "element": "choose",
        "section": "inbound",
        "xml": '<choose><when condition=\'@(((string)context.Variables["absent"]).Length > 0)\'><set-header name="X-Never" exists-action="override"><value>1</value></set-header></when></choose>',
        "errors": True,
    },
    {
        "name": "variable-missing",
        "element": "set-header",
        "section": "inbound",
        "xml": '<set-header name="X-Missing" exists-action="override"><value>@((string)context.Variables["absent"])</value></set-header>',
        "errors": True,
    },
    {
        "name": "body-not-json",
        "element": "set-variable",
        "section": "inbound",
        "xml": '<set-variable name="parsed" value="@(context.Request.Body.As<JObject>(true))" />',
        "calls": [call(body="{not json")],
        "errors": True,
    },
    {
        "name": "on-error-handled",
        "element": "return-response",
        "section": "inbound",
        "xml": '<check-header name="X-Required" failed-check-httpcode="401" failed-check-error-message="Missing header" ignore-case="true"><value>yes</value></check-header>',
        "on-error": '<set-status code="409" reason="Handled" /><set-header name="X-Error-Reason" exists-action="override"><value>@(context.LastError.Reason)</value></set-header><set-body>handled</set-body>',
    },
    {
        "name": "on-error-returns",
        "element": "return-response",
        "section": "inbound",
        "xml": '<check-header name="X-Required" failed-check-httpcode="401" failed-check-error-message="Missing header" ignore-case="true"><value>yes</value></check-header>',
        "on-error": '<return-response><set-status code="410" reason="Returned" /><set-body>@(context.LastError.Message)</set-body></return-response>',
    },
    {
        "name": "on-error-throws",
        "element": "set-header",
        "section": "inbound",
        "xml": '<check-header name="X-Required" failed-check-httpcode="401" failed-check-error-message="Missing header" ignore-case="true"><value>yes</value></check-header>',
        "on-error": '<set-header name="X-Throws" exists-action="override"><value>@(int.Parse("not a number").ToString())</value></set-header>',
    },
]


def scenario_calls(scenario: dict) -> list[dict]:
    calls = scenario.get("calls") or [call()]
    if calls == "jwt":
        now = int(time.time())
        return [
            call(headers=bearer(exp=now + 600)),
            call(),
            call(headers={"Authorization": "Bearer not-a-token"}),
            call(headers={"Authorization": "Bearer " + token(exp=now + 600)[:-4] + "AAAA"}),
            call(headers=bearer(exp=now - 600)),
            call(headers={"Authorization": "Basic " + token(exp=now + 600)}),
            call(headers=bearer()),
        ]
    if calls == "jwt-claims":
        now = int(time.time())
        good = {"exp": now + 600, "aud": "capture-audience", "iss": "capture-issuer", "role": "admin"}
        return [
            call(headers=bearer(**good)),
            call(headers=bearer(**{**good, "aud": "other"})),
            call(headers=bearer(**{**good, "iss": "other"})),
            call(headers=bearer(**{**good, "role": "reader"})),
            call(headers=bearer(aud="capture-audience", iss="capture-issuer", role="admin")),
        ]
    return calls


def document(scenario: dict, section: str | None = None, xml: str | None = None, base: str = "<base />") -> str:
    """The scenario's policy document; `section` and `xml` place something else instead."""
    parts = dict.fromkeys(("inbound", "backend", "outbound", "on-error"), base)
    for name in ("inbound", "outbound", "on-error"):
        parts[name] += scenario.get(name, "") if xml is None else ""
    target = section or scenario["section"]
    body = scenario["xml"] if xml is None else xml
    replaces = xml is None and scenario.get("replace_base")
    parts[target] = body if replaces else parts[target] + body
    return "<policies>" + "".join(f"<{name}>{parts[name]}</{name}>" for name in parts) + "</policies>"


def put_policy(client: LiveClient, path: str, xml: str) -> dict:
    response = client.arm.call(
        "PUT", path + "/policies/policy", {"properties": {"format": "rawxml", "value": xml}}, ok=REFUSED
    )
    if response.is_error:
        return {"status": response.status_code, "refusal": response.json().get("error", response.text)}
    return {"status": response.status_code}


def create_api(client: LiveClient, api_id: str) -> None:
    client.arm.put(
        f"/apis/{api_id}",
        {
            "properties": {
                "displayName": f"Capture ({api_id})",
                "path": api_id,
                "protocols": ["https"],
                "serviceUrl": BACKEND,
                "subscriptionRequired": False,
            }
        },
    )
    client.created.append(f"/apis/{api_id}")


def create_support(client: LiveClient) -> None:
    fragment = '<fragment><set-header name="X-Fragment" exists-action="override"><value>included</value></set-header></fragment>'
    client.arm.put("/policyFragments/capture-fragment", {"properties": {"format": "rawxml", "value": fragment}})
    client.created.append("/policyFragments/capture-fragment")
    client.arm.put("/backends/capture-backend", {"properties": {"protocol": "http", "url": BACKEND + "/by-id"}})


def create_operation(client: LiveClient, api_id: str, name: str, method: str, template: str) -> None:
    client.arm.put(
        f"/apis/{api_id}/operations/{name}",
        {"properties": {"displayName": name, "method": method, "urlTemplate": template}},
    )


def record(out, **entry) -> None:
    out.write(json.dumps(entry, default=str) + "\n")
    out.flush()


def traced(client: LiveClient, debug: str, path: str, request: dict, dump: bool) -> dict:
    headers = {**request["headers"], "Apim-Debug-Authorization": debug, **({"X-Dump": "1"} if dump else {})}
    response = client.gateway.request(
        request["method"], path + request.get("query", ""), content=request["body"].encode(), headers=headers
    )
    trace_id = response.headers.get("Apim-Trace-Id")
    trace = None
    if trace_id:
        trace = client.arm.call(
            "POST", "/gateways/managed/listTrace", {"traceId": trace_id}, version=DEBUG_API_VERSION, ok=REFUSED
        ).json()
    sent = {key: value for key, value in headers.items() if key != "Apim-Debug-Authorization"}
    return {
        "request": {"method": request["method"], "path": path + request.get("query", ""), "headers": sent},
        "request_body": request["body"],
        "status": response.status_code,
        "reason": response.reason_phrase,
        "headers": list(response.headers.multi_items()),
        "body": response.text,
        "trace": trace,
    }


GATEWAY_ERRORS = [
    ("operation-not-found", call(), f"/{API}/no-such-operation"),
    ("method-not-allowed", call(method="DELETE", body=""), f"/{API}/s/set-body"),
    ("api-not-found", call(), "/no-such-api/anything"),
    ("root", call(method="GET", body=""), "/"),
    ("head", call(method="HEAD", body=""), f"/{API}/s/set-body"),
    ("options-no-cors", call(method="OPTIONS", body=""), f"/{API}/s/set-body"),
    ("trailing-slash", call(), f"/{API}/s/set-body/"),
    ("upper-case-path", call(), f"/{API.upper()}/S/SET-BODY"),
]


def traces(out_dir: Path) -> None:
    client = LiveClient()
    with (out_dir / "traces.jsonl").open("a") as out:
        try:
            create_api(client, API)
            create_support(client)
            record(out, kind="api-policy", **put_policy(client, f"/apis/{API}", API_POLICY))
            saved = []
            for scenario in SCENARIOS:
                name = scenario["name"]
                template = f"/s/{name}{scenario.get('suffix', '')}"
                create_operation(client, API, name, scenario.get("method", "POST"), template)
                result = put_policy(client, f"/apis/{API}/operations/{name}", document(scenario))
                record(out, kind="saved", scenario=name, xml=document(scenario), **result)
                if "refusal" not in result:
                    saved.append((scenario, f"/{API}{template}"))
            time.sleep(client.settle_seconds + 8)
            issued = client.arm.post(
                "/gateways/managed/listDebugCredentials",
                {
                    "credentialsExpireAfter": "PT1H",
                    "apiId": os.environ["AZURE_APIM_SERVICE_ID"].rstrip("/") + f"/apis/{API}",
                    "purposes": ["tracing"],
                },
                version=DEBUG_API_VERSION,
            )
            record_scenario_calls(out, client, issued["token"], saved)
            for name, request, path in GATEWAY_ERRORS:
                for dump in (False, True):
                    captured = attempt(client, issued["token"], path, request, dump)
                    record(out, kind="call", scenario=name, call=0, dump=dump, **captured)
        finally:
            client.arm.call("DELETE", "/backends/capture-backend", ok=REFUSED)
            record(out, kind="cleanup", problems=client.cleanup())


def record_scenario_calls(out, client: LiveClient, debug: str, saved: list) -> None:
    """Send each saved scenario's calls, once more with a trace dump when it expects errors."""
    for scenario, path in saved:
        for dump in (False, True) if scenario.get("errors") else (False,):
            for index, request in enumerate(scenario_calls(scenario)):
                captured = attempt(client, debug, path, request, dump)
                record(out, kind="call", scenario=scenario["name"], call=index, dump=dump, **captured)


def attempt(client: LiveClient, debug: str, path: str, request: dict, dump: bool) -> dict:
    try:
        return traced(client, debug, path, request, dump)
    except Exception as error:  # noqa: BLE001 - one failed call must not lose the rest of the capture
        return {"request": {"method": request["method"], "path": path}, "failed": f"{type(error).__name__}: {error}"}


def placed(scenario: dict, section: str, xml: str, base: str = "<base />") -> str:
    """`xml` in `section`; the backend section holds one policy, so there it stands alone."""
    text = document(scenario, section, xml, base=base)
    return text.replace("<backend><base />", "<backend>") if section == "backend" else text


CACHE_PAIR = (
    '<policies><inbound><base /><cache-lookup vary-by-developer="false" vary-by-developer-groups="false" />{inbound}'
    "</inbound><backend><base /></backend><outbound><base />{outbound}</outbound><on-error><base /></on-error></policies>"
)
STORE = '<cache-store duration="60" />'
LOOKUP = '<cache-lookup vary-by-developer="false" vary-by-developer-groups="false" />'


def backend_section(out_dir: Path) -> None:
    """The backend column of the placement matrix, and the paired cache policies."""
    client = LiveClient()
    elements = {scenario["element"]: scenario for scenario in reversed(SCENARIOS)}
    with (out_dir / "placement.jsonl").open("a") as out:
        try:
            create_api(client, PLACEMENT_API)
            create_support(client)
            create_operation(client, PLACEMENT_API, "placed", "POST", "/placed")
            scopes = {"api": f"/apis/{PLACEMENT_API}", "operation": f"/apis/{PLACEMENT_API}/operations/placed"}
            for element, scenario in sorted(elements.items()):
                result = put_policy(client, scopes["api"], placed(scenario, "backend", scenario["xml"]))
                record(out, element=element, scope="api", section="backend", alone=True, **result)
            pairs = {
                "paired": CACHE_PAIR.format(inbound="", outbound=STORE),
                "store twice": CACHE_PAIR.format(inbound="", outbound=STORE * 2),
                "lookup twice": CACHE_PAIR.format(inbound=LOOKUP, outbound=STORE),
                "both twice": CACHE_PAIR.format(inbound=LOOKUP, outbound=STORE * 2),
            }
            for scope, path in scopes.items():
                for label, xml in pairs.items():
                    record(
                        out,
                        element="cache-lookup+cache-store",
                        scope=scope,
                        variant=label,
                        **put_policy(client, path, xml),
                    )
        finally:
            client.arm.call("DELETE", "/backends/capture-backend", ok=REFUSED)
            record(out, kind="cleanup", problems=client.cleanup())


def placement(out_dir: Path) -> None:
    client = LiveClient()
    original = client.arm.get("/policies/policy", params={"format": "rawxml"})["properties"]["value"]
    (out_dir / "global-policy-before.xml").write_text(original)
    elements = {scenario["element"]: scenario for scenario in reversed(SCENARIOS)}
    with (out_dir / "placement.jsonl").open("a") as out:
        try:
            create_api(client, PLACEMENT_API)
            create_support(client)
            create_operation(client, PLACEMENT_API, "placed", "POST", "/placed")
            scopes = {"api": f"/apis/{PLACEMENT_API}", "operation": f"/apis/{PLACEMENT_API}/operations/placed"}
            for element, scenario in sorted(elements.items()):
                accepted = None
                for section in ("inbound", "backend", "outbound", "on-error"):
                    result = put_policy(client, scopes["api"], placed(scenario, section, scenario["xml"]))
                    record(out, element=element, scope="api", section=section, **result)
                    accepted = accepted or (section if "refusal" not in result else None)
                section = accepted or scenario["section"]
                result = put_policy(client, scopes["operation"], document(scenario, section, scenario["xml"]))
                record(out, element=element, scope="operation", section=section, **result)
                twice = document(scenario, section, scenario["xml"] * 2)
                record(
                    out,
                    element=element,
                    scope="api",
                    section=section,
                    twice=True,
                    **put_policy(client, scopes["api"], twice),
                )
                try:
                    at_global = document(scenario, section, scenario["xml"], base="").replace(
                        "<backend></backend>", "<backend><forward-request /></backend>"
                    )
                    result = put_policy(client, "", at_global)
                finally:
                    put_policy(client, "", original)
                record(out, element=element, scope="global", section=section, **result)
        finally:
            restored = put_policy(client, "", original)
            client.arm.call("DELETE", "/backends/capture-backend", ok=REFUSED)
            record(out, kind="cleanup", global_restored=restored, problems=client.cleanup())


def product_placement(out_dir: Path) -> None:
    """The placement matrix at product scope, on a product of its own with no APIs in it."""
    client = LiveClient()
    elements = {scenario["element"]: scenario for scenario in reversed(SCENARIOS)}
    path = f"/products/{PLACEMENT_API}"

    def attempt_at(out, element: str, xml: str, **labels) -> bool:
        result = put_policy(client, path, xml)
        if (result.get("refusal") or {}).get("code") == "RequestDisallowedByPolicy":
            raise SystemExit(
                "Azure Policy on the subscription does not allow service/products/policies; nothing to record"
            )
        record(out, element=element, scope="product", **labels, xml=xml, **result)
        return "refusal" not in result

    with (out_dir / "placement.jsonl").open("a") as out:
        try:
            properties = {"displayName": PLACEMENT_API, "state": "notPublished", "subscriptionRequired": True}
            client.arm.put(path, {"properties": properties})
            client.created.append(path)
            create_support(client)
            for element, scenario in sorted(elements.items()):
                accepted = None
                for section in ("inbound", "backend", "outbound", "on-error"):
                    xml = document(scenario, section, scenario["xml"])
                    if attempt_at(out, element, xml, section=section):
                        accepted = accepted or section
                alone = placed(scenario, "backend", scenario["xml"])
                attempt_at(out, element, alone, section="backend", alone=True)
                section = accepted or scenario["section"]
                attempt_at(out, element, document(scenario, section, scenario["xml"] * 2), section=section, twice=True)
            pairs = {
                "paired": CACHE_PAIR.format(inbound="", outbound=STORE),
                "store twice": CACHE_PAIR.format(inbound="", outbound=STORE * 2),
                "lookup twice": CACHE_PAIR.format(inbound=LOOKUP, outbound=STORE),
                "both twice": CACHE_PAIR.format(inbound=LOOKUP, outbound=STORE * 2),
            }
            for label, xml in pairs.items():
                attempt_at(out, "cache-lookup+cache-store", xml, variant=label)
        finally:
            client.arm.call("DELETE", "/backends/capture-backend", ok=REFUSED)
            record(out, kind="cleanup", problems=client.cleanup())


if __name__ == "__main__":
    target = Path(sys.argv[2])
    target.mkdir(parents=True, exist_ok=True)
    {
        "traces": traces,
        "placement": placement,
        "backend-section": backend_section,
        "product-placement": product_placement,
    }[sys.argv[1]](target)
