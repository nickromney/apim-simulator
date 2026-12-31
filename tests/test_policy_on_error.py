"""Policy errors and expression failures enter the on-error section.

Docs: https://learn.microsoft.com/en-us/azure/api-management/api-management-error-handling-policies
"""

from __future__ import annotations

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import GatewayConfig, RouteConfig
from app.main import create_app

ERROR_HEADERS = """
    <set-header name="err-source"><value>@(context.LastError.Source)</value></set-header>
    <set-header name="err-reason"><value>@(context.LastError.Reason)</value></set-header>
    <set-header name="err-message"><value>@(context.LastError.Message)</value></set-header>
    <set-header name="err-section"><value>@(context.LastError.Section)</value></set-header>
    <set-header name="err-scope"><value>@(context.LastError.Scope)</value></set-header>
    <set-header name="err-path"><value>@(context.LastError.Path)</value></set-header>
    <set-header name="err-policy-id"><value>@(context.LastError.PolicyId)</value></set-header>
    <set-header name="err-status"><value>@(context.Response.StatusCode.ToString())</value></set-header>
"""


def _client(policy: str, *, upstream_calls: list[httpx.Request] | None = None) -> TestClient:
    def handler(request: httpx.Request) -> httpx.Response:
        if upstream_calls is not None:
            upstream_calls.append(request)
        return httpx.Response(200, text="ok")

    config = GatewayConfig(
        allow_anonymous=True,
        proxy_streaming=False,
        routes=[
            RouteConfig(
                name="on-error-test",
                path_prefix="/api",
                upstream_base_url="http://backend.example:8080",
                policies_xml=policy,
            )
        ],
    )
    app = create_app(config=config, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    return TestClient(app, raise_server_exceptions=False)


def test_check_header_refusal_enters_on_error_and_returns_its_response() -> None:
    """A check-header refusal is a predefined error: control jumps to on-error."""
    policy = """
    <policies>
      <inbound><check-header name="x-required" failed-check-httpcode="403" failed-check-error-message="Header x-required was not found in the request. Access denied." ignore-case="false" /></inbound>
      <on-error>
        <return-response>
          <set-status code="418" />
          <set-header name="err-source"><value>@(context.LastError.Source)</value></set-header>
          <set-header name="err-reason"><value>@(context.LastError.Reason)</value></set-header>
          <set-header name="err-section"><value>@(context.LastError.Section)</value></set-header>
          <set-header name="err-status"><value>@(context.Response.StatusCode.ToString())</value></set-header>
        </return-response>
      </on-error>
    </policies>
    """
    with _client(policy) as client:
        response = client.get("/api/x")

    assert response.status_code == 418
    assert response.headers["err-source"] == "check-header"
    assert response.headers["err-reason"] == "HeaderNotFound"
    assert response.headers["err-section"] == "inbound"
    assert response.headers["err-status"] == "418"


def test_on_error_without_return_response_keeps_error_response_and_adds_headers() -> None:
    """The learn example sets headers in on-error and the caller still gets the error response."""
    policy = f"""
    <policies>
      <inbound><check-header name="x-required" failed-check-httpcode="403" failed-check-error-message="denied" ignore-case="false" /></inbound>
      <on-error>{ERROR_HEADERS}</on-error>
    </policies>
    """
    with _client(policy) as client:
        response = client.get("/api/x")

    assert response.status_code == 403
    assert response.json() == {"statusCode": 403, "message": "denied"}
    assert response.headers["err-source"] == "check-header"
    # LastError keeps the gateway's own account; the configured message is only what the caller is told.
    assert response.headers["err-message"] == "Header x-required was not found in the request. Access denied."
    assert response.headers["err-section"] == "inbound"
    assert response.headers["err-status"] == "403"
    assert response.headers["err-scope"] != ""


def test_refusal_without_on_error_is_unchanged() -> None:
    policy = '<policies><inbound><check-header name="x-required" failed-check-httpcode="403" failed-check-error-message="denied" ignore-case="false" /></inbound></policies>'
    with _client(policy) as client:
        response = client.get("/api/x")

    assert response.status_code == 403
    assert response.json() == {"statusCode": 403, "message": "denied"}


def test_return_response_is_not_an_error() -> None:
    policy = f"""
    <policies>
      <inbound><return-response><set-status code="202" /></return-response></inbound>
      <on-error>{ERROR_HEADERS}</on-error>
    </policies>
    """
    with _client(policy) as client:
        response = client.get("/api/x")

    assert response.status_code == 202
    assert "err-source" not in response.headers


def test_rate_limit_exceeded_reports_documented_reason() -> None:
    policy = f"""
    <policies>
      <inbound><rate-limit-by-key calls="1" renewal-period="60" counter-key="k" /></inbound>
      <on-error>{ERROR_HEADERS}</on-error>
    </policies>
    """
    with _client(policy) as client:
        assert client.get("/api/x").status_code == 200
        response = client.get("/api/x")

    assert response.status_code == 429
    assert response.headers["err-source"] == "rate-limit-by-key"
    assert response.headers["err-reason"] == "RateLimitExceeded"


def test_validate_jwt_failure_reports_token_not_present() -> None:
    policy = f"""
    <policies>
      <inbound><validate-jwt header-name="Authorization" require-scheme="Bearer"><openid-config url="http://idp.example/.well-known/openid-configuration" /></validate-jwt></inbound>
      <on-error>{ERROR_HEADERS}</on-error>
    </policies>
    """
    with _client(policy) as client:
        response = client.get("/api/x")

    assert response.status_code == 401
    assert response.headers["err-source"] == "validate-jwt"
    assert response.headers["err-reason"] == "TokenNotPresent"


def test_unknown_backend_id_enters_on_error() -> None:
    """A policy that raises stops processing and jumps to on-error.

    A literal unknown ID is rejected at load, so the ID is an expression that only fails at run time.
    """
    calls: list[httpx.Request] = []
    policy = f"""
    <policies>
      <inbound><set-backend-service backend-id="@(&quot;missing&quot;)" /></inbound>
      <on-error>{ERROR_HEADERS}</on-error>
    </policies>
    """
    with _client(policy, upstream_calls=calls) as client:
        response = client.get("/api/x")

    assert response.status_code == 500
    assert response.headers["err-source"] == "set-backend-service"
    assert response.headers["err-section"] == "inbound"
    assert "missing" in response.headers["err-message"]
    assert calls == []


def test_expression_failure_enters_on_error_with_documented_reason() -> None:
    policy = f"""
    <policies>
      <inbound><set-variable name="v" value="@(1 / 0)" /></inbound>
      <on-error>{ERROR_HEADERS}</on-error>
    </policies>
    """
    with _client(policy) as client:
        response = client.get("/api/x")

    assert response.status_code == 500
    assert response.headers["err-source"] == "set-variable"
    assert response.headers["err-reason"] == "ExpressionValueEvaluationFailure"
    assert response.headers["err-section"] == "inbound"


def test_last_error_reports_nested_policy_path_and_id() -> None:
    """LastError exposes nested policy hierarchy and the failing policy id.

    https://learn.microsoft.com/en-us/azure/api-management/api-management-error-handling-policies
    """
    policy = f"""
    <policies>
      <inbound>
        <choose>
          <when condition="true">
            <set-variable id="failing-variable" name="v" value="@(1 / 0)" />
          </when>
        </choose>
      </inbound>
      <on-error>{ERROR_HEADERS}</on-error>
    </policies>
    """
    with _client(policy) as client:
        response = client.get("/api/x")

    assert response.headers["err-path"] == r"choose[1]\when[1]\set-variable[1]"
    assert response.headers["err-policy-id"] == "failing-variable"


def test_expression_failure_without_on_error_returns_apim_500_body() -> None:
    policy = '<policies><inbound><set-variable name="v" value="@(1 / 0)" /></inbound></policies>'
    with _client(policy) as client:
        response = client.get("/api/x")

    assert response.status_code == 500
    payload = json.loads(response.text)
    assert payload["statusCode"] == 500
    assert payload["message"] == "Internal server error"


def test_outbound_expression_failure_enters_on_error() -> None:
    policy = f"""
    <policies>
      <outbound><set-header name="h"><value>@(int.Parse(&quot;x&quot;).ToString())</value></set-header></outbound>
      <on-error>{ERROR_HEADERS}</on-error>
    </policies>
    """
    with _client(policy) as client:
        response = client.get("/api/x")

    assert response.status_code == 500
    assert response.headers["err-source"] == "set-header"
    assert response.headers["err-section"] == "outbound"
    assert response.headers["err-reason"] == "ExpressionValueEvaluationFailure"


@pytest.mark.parametrize(
    ("refusal", "reason", "message"),
    [
        (
            '<validate-status-code id="status" unspecified-status-code-action="prevent" />',
            "StatusCodeNotDefined",
            "Response status code 200 is not allowed.",
        ),
        (
            '<validate-content id="content" unspecified-content-type-action="prevent" max-size="100" '
            'size-exceeded-action="prevent"><content type="application/json" validate-as="json" '
            'action="prevent" /></validate-content>',
            "ContentTypeNotDefined",
            "Unspecified content type text/plain is not allowed.",
        ),
        (
            '<validate-headers id="headers" specified-header-action="ignore" '
            'unspecified-header-action="prevent"><header name="content-length" '
            'action="ignore" /></validate-headers>',
            "ResponseHeaderNotDefined",
            "Unspecified header Content-Type is not allowed.",
        ),
    ],
)
def test_outbound_validation_refusal_enters_on_error(refusal: str, reason: str, message: str) -> None:
    """Outbound validation prevent errors jump to on-error with response details.

    https://learn.microsoft.com/en-us/azure/api-management/api-management-error-handling-policies
    https://learn.microsoft.com/en-us/azure/api-management/validate-status-code-policy
    https://learn.microsoft.com/en-us/azure/api-management/validate-content-policy
    https://learn.microsoft.com/en-us/azure/api-management/validate-headers-policy
    """
    policy = f"""
    <policies>
      <outbound>{refusal}</outbound>
      <on-error>{ERROR_HEADERS}</on-error>
    </policies>
    """
    with _client(policy) as client:
        response = client.get("/api/x")

    assert response.status_code == 502
    assert response.json() == {
        "statusCode": 502,
        "message": "The request could not be processed due to an internal error. Contact the API owner.",
    }
    assert response.headers["err-source"] in {"validate-status-code", "validate-content", "validate-headers"}
    assert response.headers["err-reason"] == reason
    assert response.headers["err-message"] == message
    assert response.headers["err-section"] == "outbound"
    assert response.headers["err-status"] == "502"
    assert response.headers["err-scope"] == "route"  # the kind of scope alone, as a live gateway gives it
    assert response.headers["err-policy-id"] in {"status", "content", "headers"}


def test_outbound_return_response_does_not_enter_on_error() -> None:
    """A deliberate outbound return-response is not an error.

    https://learn.microsoft.com/en-us/azure/api-management/api-management-error-handling-policies
    https://learn.microsoft.com/en-us/azure/api-management/return-response-policy
    """
    policy = f"""
    <policies>
      <outbound><return-response><set-status code="202" /></return-response></outbound>
      <on-error>{ERROR_HEADERS}</on-error>
    </policies>
    """
    with _client(policy) as client:
        response = client.get("/api/x")

    assert response.status_code == 202
    assert "err-source" not in response.headers


def test_outbound_validation_on_error_response_replaces_refusal() -> None:
    """A return-response in on-error replaces an outbound validation refusal.

    https://learn.microsoft.com/en-us/azure/api-management/api-management-error-handling-policies
    https://learn.microsoft.com/en-us/azure/api-management/validate-status-code-policy
    """
    policy = """
    <policies>
      <outbound><validate-status-code unspecified-status-code-action="prevent" /></outbound>
      <on-error>
        <return-response>
          <set-status code="418" />
          <set-header name="err-source"><value>@(context.LastError.Source)</value></set-header>
        </return-response>
      </on-error>
    </policies>
    """
    with _client(policy) as client:
        response = client.get("/api/x")

    assert response.status_code == 418
    assert response.headers["err-source"] == "validate-status-code"
    assert response.text == ""


def test_last_error_reports_the_policy_reason_and_envelope_message() -> None:
    """LastError carries the predefined Reason and the gateway's own message, not the configured one.

    https://learn.microsoft.com/en-us/azure/api-management/api-management-error-handling-policies
    """
    policy = """<policies>
      <inbound><check-header name="x-required" failed-check-httpcode="403" failed-check-error-message="nope" ignore-case="false"><value>ok</value></check-header></inbound>
      <on-error>
        <set-header name="err-reason" exists-action="override"><value>@(context.LastError.Reason)</value></set-header>
        <set-header name="err-message" exists-action="override"><value>@(context.LastError.Message)</value></set-header>
      </on-error>
    </policies>"""
    with _client(policy) as client:
        response = client.get("/api/x", headers={"x-required": "wrong"})

    assert response.status_code == 403
    assert response.headers["err-reason"] == "HeaderValueNotAllowed"
    assert response.headers["err-message"] == "Header x-required does not contain required value. Access denied."


def test_on_error_sends_each_value_of_a_header() -> None:
    policy = """
    <policies>
      <inbound><check-header name="x-required" failed-check-httpcode="403" failed-check-error-message="no" ignore-case="false" /></inbound>
      <on-error><set-header name="Set-Cookie" exists-action="override"><value>a=1</value><value>b=2</value></set-header></on-error>
    </policies>
    """
    with _client(policy) as client:
        response = client.get("/api/x")
    assert response.status_code == 403
    assert response.headers.get_list("set-cookie") == ["a=1", "b=2"]


def test_last_error_is_the_refusing_policys_own() -> None:
    """A validation that only detects leaves its finding behind; the quota that then refuses must not report it."""
    policy = f"""
    <policies>
      <inbound>
        <validate-content unspecified-content-type-action="detect" max-size="1" size-exceeded-action="detect" errors-variable-name="found" />
        <quota-by-key calls="1" renewal-period="300" counter-key="k" />
      </inbound>
      <on-error>{ERROR_HEADERS}</on-error>
    </policies>
    """
    with _client(policy) as client:
        for _ in range(2):
            response = client.post("/api/x", content=b"hello world", headers={"content-type": "text/plain"})
    assert response.status_code == 403
    assert response.headers["err-reason"] == "QuotaExceeded"
    assert response.headers["err-message"].startswith("Out of call volume quota.")


def test_an_error_in_a_retry_around_forward_request_enters_on_error() -> None:
    policy = f"""
    <policies>
      <inbound />
      <backend><retry condition="@(int.Parse(&quot;x&quot;) == 1)" count="2" interval="0"><forward-request /></retry></backend>
      <outbound />
      <on-error>{ERROR_HEADERS}</on-error>
    </policies>
    """
    with _client(policy) as client:
        response = client.get("/api/x")
    assert response.status_code == 500
    assert response.headers["err-source"] == "retry"
    assert response.headers["err-reason"] == "ExpressionValueEvaluationFailure"
    assert response.headers["err-section"] == "backend"
