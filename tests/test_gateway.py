from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import re
import threading
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlunsplit

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException
from fastapi.testclient import TestClient
from jwt.algorithms import RSAAlgorithm
from management_auth import OPERATOR
from starlette.requests import Request

import app.main as app_main
from app.config import (
    ApiConfig,
    ApiReleaseConfig,
    ApiRevisionConfig,
    ApiSchemaConfig,
    ApiVersioningScheme,
    ApiVersionSetConfig,
    BackendConfig,
    ClientCertificateConfig,
    ClientCertificateMode,
    DiagnosticConfig,
    DiagnosticDataMaskingConfig,
    DiagnosticHttpMessageConfig,
    DiagnosticMaskingRuleConfig,
    GatewayConfig,
    GroupConfig,
    LoggerApplicationInsightsConfig,
    LoggerConfig,
    NamedValueConfig,
    OIDCConfig,
    OperationConfig,
    OperationParameterConfig,
    OperationRepresentationConfig,
    OperationRequestMetadataConfig,
    OperationResponseMetadataConfig,
    ProductConfig,
    ProductState,
    RouteAuthzConfig,
    RouteConfig,
    Subscription,
    SubscriptionConfig,
    SubscriptionKeyPair,
    SubscriptionState,
    TagConfig,
    TrustedClientCertificateConfig,
    UserConfig,
    load_config,
)
from app.control_plane import ControlPlaneConfig
from app.main import _cached_gateway_response, create_app
from app.policy import PolicyRequest, PolicyRuntime
from app.policy_format import as_azure_returns


def _make_rsa_jwks() -> tuple[dict, rsa.RSAPrivateKey]:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_jwk = json.loads(RSAAlgorithm.to_jwk(private_key.public_key()))
    public_jwk["kid"] = "test-kid"
    public_jwk["use"] = "sig"
    return {"keys": [public_jwk]}, private_key


def _make_token(
    *, private_key: rsa.RSAPrivateKey, issuer: str, audience: str, extra_claims: dict[str, Any] | None = None
) -> str:
    claims = {
        "sub": "user-123",
        "email": "demo@dev.test",
        "name": "Demo User",
        "preferred_username": "demo@dev.test",
        "iss": issuer,
        "aud": audience,
    }
    if extra_claims:
        claims.update(extra_claims)
    return jwt.encode(claims, private_key, algorithm="RS256", headers={"kid": "test-kid"})


def _http_url(target: str) -> str:
    host, _, remainder = target.partition("/")
    path, _, query = remainder.partition("?")
    return urlunsplit(("http", host, f"/{path}" if path else "", query, ""))


def _make_cached_request() -> tuple[SimpleNamespace, Request]:
    app = SimpleNamespace(state=SimpleNamespace(trace_store={}))

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/catalog",
        "headers": [],
        "query_string": b"",
        "app": app,
    }
    return app, Request(scope, receive)


@pytest.mark.contract("GW-HEALTH")
def test_health() -> None:
    app = create_app(
        config=GatewayConfig(
            allow_anonymous=True,
            routes=[
                RouteConfig(
                    name="r1", path_prefix="/api", upstream_base_url=_http_url("upstream"), upstream_path_prefix="/api"
                )
            ],
        )
    )
    with TestClient(app) as client:
        resp = client.get("/apim/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "healthy"}


def test_gateway_errors_use_apim_envelope_without_changing_management_errors() -> None:
    """Gateway callers receive APIM's error shape; management keeps FastAPI's shape.

    https://learn.microsoft.com/en-us/samples/azure/azure-quickstart-templates/front-door-standard-premium-api-management-external/
    """
    app = create_app(
        config=GatewayConfig(
            allow_anonymous=True,
            control_plane=ControlPlaneConfig(enabled=True),
        )
    )

    with TestClient(app) as client:
        gateway_error = client.get("/not-an-api")
        management_error = client.get("/apim/management/status")

    assert gateway_error.status_code == 404
    assert gateway_error.json() == {"statusCode": 404, "message": "Resource not found"}
    assert gateway_error.headers["content-type"] == "application/json"
    assert management_error.status_code == 401
    assert management_error.json() == {"detail": "A signed bearer token is required"}


def test_request_body_limit_returns_gateway_envelope() -> None:
    """The simulator's request-size rejection uses the gateway envelope.

    https://learn.microsoft.com/en-us/azure/api-management/validate-content-policy
    """

    def handler(_: httpx.Request) -> httpx.Response:
        raise AssertionError("upstream called")

    app = create_app(
        config=GatewayConfig(
            allow_anonymous=True,
            max_request_body_bytes=2,
            routes=[RouteConfig(name="r1", path_prefix="/api", upstream_base_url=_http_url("upstream"))],
        ),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    with TestClient(app) as client:
        resp = client.post("/api/submit", content=b"too large")

    assert resp.status_code == 413
    assert resp.json() == {"statusCode": 413, "message": "Request body too large"}


def test_backend_connection_failure_returns_gateway_envelope() -> None:
    """A backend that can't be reached is a BackendConnectionFailure, answered with 500.

    https://learn.microsoft.com/en-us/azure/api-management/api-management-error-handling-policies
    """

    def handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline", request=req)

    app = create_app(
        config=GatewayConfig(
            allow_anonymous=True,
            routes=[RouteConfig(name="r1", path_prefix="/api", upstream_base_url=_http_url("upstream"))],
        ),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    with TestClient(app) as client:
        resp = client.get("/api/health")

    assert resp.status_code == 500
    body = resp.json()
    assert body["statusCode"] == 500
    assert body["message"] == "Internal server error"
    assert body["activityId"]


@pytest.mark.contract("GW-ROOT-HINT")
def test_root_hint_lists_builtin_entrypoints(monkeypatch) -> None:
    monkeypatch.delenv("OPERATOR_CONSOLE_URL", raising=False)
    app = create_app(
        config=GatewayConfig(
            allow_anonymous=True,
            control_plane=ControlPlaneConfig(enabled=True),
            routes=[
                RouteConfig(
                    name="r1", path_prefix="/api", upstream_base_url=_http_url("upstream"), upstream_path_prefix="/api"
                )
            ],
        )
    )

    with TestClient(app) as client:
        resp = client.get("/")

    assert resp.status_code == 200
    assert resp.json() == {
        "service": "Local APIM Simulator",
        "message": "This is an API gateway. Try /status-0123456789abcdef, /apim/startup, or one of the configured route prefixes.",
        "gateway_endpoints": ["/status-0123456789abcdef", "/apim/health", "/apim/startup"],
        "route_prefixes": ["/api"],
        "management": {
            "enabled": True,
            "status_path": "/apim/management/status",
            "required_header": "Authorization: Bearer <token>",
            "token_path": None,
        },
        "operator_console": {
            "url": "/apim/console/",
            "note": "Open it in a browser. The gateway serves it.",
        },
    }


@pytest.mark.contract("ROUTE-HOST-MATCH")
def test_route_host_match_selects_expected_upstream() -> None:
    seen_urls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen_urls.append(str(req.url))
        return httpx.Response(200, json={"ok": True})

    app = create_app(
        config=GatewayConfig(
            allow_anonymous=True,
            routes=[
                RouteConfig(
                    name="dev",
                    path_prefix="/api",
                    host_match=["dev.apim.127.0.0.1.sslip.io"],
                    upstream_base_url=_http_url("upstream-dev"),
                    upstream_path_prefix="/api",
                ),
                RouteConfig(
                    name="uat",
                    path_prefix="/api",
                    host_match=["uat.apim.127.0.0.1.sslip.io"],
                    upstream_base_url=_http_url("upstream-uat"),
                    upstream_path_prefix="/api",
                ),
            ],
        ),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    with TestClient(app) as client:
        resp = client.get("/api/v1/health", headers={"Host": "uat.apim.127.0.0.1.sslip.io:443"})

    assert resp.status_code == 200
    assert seen_urls == [_http_url("upstream-uat/api/v1/health")]


def test_route_host_match_prefers_x_forwarded_host() -> None:
    seen_urls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen_urls.append(str(req.url))
        return httpx.Response(200, json={"ok": True})

    app = create_app(
        config=GatewayConfig(
            network_security={"allow_simulated_forwarded_headers": True},
            allow_anonymous=True,
            routes=[
                RouteConfig(
                    name="dev",
                    path_prefix="/api",
                    host_match=["dev.apim.127.0.0.1.sslip.io"],
                    upstream_base_url=_http_url("upstream-dev"),
                    upstream_path_prefix="/api",
                ),
                RouteConfig(
                    name="uat",
                    path_prefix="/api",
                    host_match=["uat.apim.127.0.0.1.sslip.io"],
                    upstream_base_url=_http_url("upstream-uat"),
                    upstream_path_prefix="/api",
                ),
            ],
        ),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    with TestClient(app) as client:
        resp = client.get(
            "/api/v1/health",
            headers={
                "Host": "dev.apim.127.0.0.1.sslip.io",
                "X-Forwarded-Host": "uat.apim.127.0.0.1.sslip.io",
            },
        )

    assert resp.status_code == 200
    assert seen_urls == [_http_url("upstream-uat/api/v1/health")]


@pytest.mark.contract("TRACE-LOOKUP")
def test_trace_headers_and_trace_lookup_work() -> None:
    config = GatewayConfig(
        allow_anonymous=True,
        trace_enabled=True,
        trace_allow_unauthenticated=True,
        proxy_streaming=False,
        emit_simulator_response_headers=True,
        routes=[
            RouteConfig(
                name="r1", path_prefix="/api", upstream_base_url=_http_url("upstream"), upstream_path_prefix="/api"
            )
        ],
    )

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True})

    app = create_app(config=config, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    with TestClient(app) as client:
        resp = client.get("/api/health", headers={"x-apim-trace": "true"})
        trace_id = resp.headers.get("x-apim-trace-id")
        corr_id = resp.headers.get("x-correlation-id")
        assert trace_id
        assert corr_id

        trace = client.get(f"/apim/trace/{trace_id}")

    assert resp.status_code == 200
    assert trace.status_code == 200
    payload = trace.json()
    assert payload["route"] == "r1"
    assert payload["correlation_id"] == corr_id


@pytest.mark.contract("AUTH-SUBSCRIPTION-REQUIRED")
def test_missing_subscription_key_returns_401() -> None:
    """APIM uses its subscription-key 401 envelope and challenge header.

    https://learn.microsoft.com/en-us/troubleshoot/azure/api-mgmt/availability/unauthorized-errors-invoke-apis
    """
    issuer = _http_url("issuer.example")
    audience = "api"
    jwks, private_key = _make_rsa_jwks()
    token = _make_token(private_key=private_key, issuer=issuer, audience=audience)

    config = GatewayConfig(
        allow_anonymous=False,
        oidc=OIDCConfig(issuer=issuer, audience=audience, jwks=jwks),
        subscription=SubscriptionConfig(
            required=True,
            subscriptions={
                "demo": Subscription(
                    id="sub1", name="demo", keys=SubscriptionKeyPair(primary="good", secondary="good2")
                )
            },
        ),
        routes=[
            RouteConfig(
                name="r1", path_prefix="/api", upstream_base_url=_http_url("upstream"), upstream_path_prefix="/api"
            )
        ],
    )
    app = create_app(
        config=config, http_client=httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200)))
    )

    with TestClient(app) as client:
        resp = client.get("/api/v1/health", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 401
    assert resp.json() == {
        "statusCode": 401,
        "message": "Access denied due to missing subscription key. Make sure to include subscription key when making requests to an API.",
    }
    assert resp.headers["content-type"] == "application/json"
    assert (
        resp.headers["www-authenticate"]
        == 'AzureApiManagementKey realm="http://testserver/api",name="Ocp-Apim-Subscription-Key",type="header"'
    )


def test_invalid_subscription_key_returns_apim_401() -> None:
    """APIM uses the same 401 message for an invalid subscription key.

    https://learn.microsoft.com/en-us/azure/api-management/api-management-error-handling-policies
    """
    config = GatewayConfig(
        allow_anonymous=True,
        subscription=SubscriptionConfig(
            required=True,
            subscriptions={
                "demo": Subscription(
                    id="sub1", name="demo", keys=SubscriptionKeyPair(primary="good", secondary="good2")
                )
            },
        ),
        routes=[RouteConfig(name="r1", path_prefix="/api", upstream_base_url=_http_url("upstream"))],
    )
    app = create_app(config=config)

    with TestClient(app) as client:
        resp = client.get("/api/v1/health", headers={"Ocp-Apim-Subscription-Key": "wrong"})

    assert resp.status_code == 401
    assert resp.json() == {
        "statusCode": 401,
        "message": "Access denied due to invalid subscription key. Make sure to provide a valid key for an active subscription.",
    }
    assert (
        resp.headers["www-authenticate"]
        == 'AzureApiManagementKey realm="http://testserver/api",name="Ocp-Apim-Subscription-Key",type="header"'
    )


def test_bearer_only_mode_works_when_subscriptions_are_disabled() -> None:
    issuer = _http_url("issuer.example")
    audience = "frontend-app"
    jwks, private_key = _make_rsa_jwks()
    token = _make_token(private_key=private_key, issuer=issuer, audience=audience)

    app = create_app(
        config=GatewayConfig(
            allow_anonymous=False,
            oidc=OIDCConfig(issuer=issuer, audience=audience, jwks=jwks),
            subscription=SubscriptionConfig(required=False),
            routes=[
                RouteConfig(
                    name="r1",
                    path_prefix="/api",
                    upstream_base_url=_http_url("upstream"),
                    upstream_path_prefix="/api",
                )
            ],
        ),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"ok": True}))),
    )

    with TestClient(app) as client:
        resp = client.get("/api/v1/health", headers={"Authorization": f"Bearer {token}"})

    assert resp.status_code == 200


def test_anonymous_mode_can_still_require_subscription_key_for_product() -> None:
    app = create_app(
        config=GatewayConfig(
            allow_anonymous=True,
            products={"p1": ProductConfig(name="p1", require_subscription=True)},
            subscription=SubscriptionConfig(
                required=True,
                subscriptions={
                    "demo": Subscription(
                        id="sub1",
                        name="demo",
                        keys=SubscriptionKeyPair(primary="good", secondary="good2"),
                        products=["p1"],
                    )
                },
            ),
            routes=[
                RouteConfig(
                    name="r1",
                    path_prefix="/mcp",
                    upstream_base_url=_http_url("upstream"),
                    upstream_path_prefix="/mcp",
                    product="p1",
                )
            ],
        ),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"ok": True}))),
    )

    with TestClient(app) as client:
        missing = client.post("/mcp")
        allowed = client.post("/mcp", headers={"Ocp-Apim-Subscription-Key": "good"})

    assert missing.status_code == 401
    assert missing.json() == {
        "statusCode": 401,
        "message": "Access denied due to missing subscription key. Make sure to include subscription key when making requests to an API.",
    }
    assert allowed.status_code == 200


def test_multi_oidc_provider_selection_by_issuer() -> None:
    issuer1 = _http_url("issuer1.example")
    audience1 = "api1"
    issuer2 = _http_url("issuer2.example")
    audience2 = "api2"
    jwks, private_key = _make_rsa_jwks()
    token = _make_token(private_key=private_key, issuer=issuer2, audience=audience2)

    config = GatewayConfig(
        allow_anonymous=False,
        oidc_providers={
            "p1": OIDCConfig(issuer=issuer1, audience=audience1, jwks=jwks),
            "p2": OIDCConfig(issuer=issuer2, audience=audience2, jwks=jwks),
        },
        subscription=SubscriptionConfig(
            required=True,
            subscriptions={
                "demo": Subscription(
                    id="sub1",
                    name="demo",
                    keys=SubscriptionKeyPair(primary="good", secondary="good2"),
                )
            },
        ),
        routes=[
            RouteConfig(
                name="r1", path_prefix="/api", upstream_base_url=_http_url("upstream"), upstream_path_prefix="/api"
            )
        ],
    )

    app = create_app(
        config=config,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"ok": True}))),
    )
    with TestClient(app) as client:
        resp = client.get(
            "/api/v1/health",
            headers={
                "Authorization": f"Bearer {token}",
                "Ocp-Apim-Subscription-Key": "good",
            },
        )
    assert resp.status_code == 200


def test_subscription_bypass_allows_missing_key() -> None:
    issuer = _http_url("issuer.example")
    audience = "api"
    jwks, private_key = _make_rsa_jwks()
    token = _make_token(private_key=private_key, issuer=issuer, audience=audience)

    config = GatewayConfig.model_validate(
        {
            "allow_anonymous": False,
            "network_security": {"allow_simulated_forwarded_headers": True},
            "allowed_origins": ["*"],
            "products": {"p1": {"name": "p1", "require_subscription": True}},
            "oidc": {"issuer": issuer, "audience": audience, "jwks": jwks},
            "subscription": {
                "required": True,
                "subscriptions": {
                    "demo": {
                        "id": "sub1",
                        "name": "demo",
                        "keys": {"primary": "good", "secondary": "good2"},
                        "products": ["p1"],
                    }
                },
                "bypass": [{"header": "X-Forwarded-For", "starts_with": "10.100.0"}],
            },
            "routes": [
                {
                    "name": "r1",
                    "path_prefix": "/api",
                    "upstream_base_url": _http_url("upstream"),
                    "upstream_path_prefix": "/api",
                    "product": "p1",
                }
            ],
        }
    )

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url == httpx.URL(_http_url("upstream/api/v1/health"))
        return httpx.Response(200, json={"ok": True})

    app = create_app(config=config, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    with TestClient(app) as client:
        resp = client.get(
            "/api/v1/health",
            headers={"Authorization": f"Bearer {token}", "X-Forwarded-For": "10.100.0.9"},
        )
    assert resp.status_code == 200


def test_subscription_key_query_param_works() -> None:
    """APIM checks the default query name when no subscription header exists.

    https://learn.microsoft.com/en-us/azure/api-management/api-management-subscriptions
    """
    issuer = _http_url("issuer.example")
    audience = "api"
    jwks, private_key = _make_rsa_jwks()
    token = _make_token(private_key=private_key, issuer=issuer, audience=audience)

    def handler(req: httpx.Request) -> httpx.Response:
        assert "ocp-apim-subscription-key" not in req.headers
        assert req.url.params["subscription-key"] == "good"
        return httpx.Response(200, json={"ok": True})

    config = GatewayConfig(
        allow_anonymous=False,
        oidc=OIDCConfig(issuer=issuer, audience=audience, jwks=jwks),
        subscription=SubscriptionConfig(
            required=True,
            subscriptions={
                "demo": Subscription(
                    id="sub1",
                    name="demo",
                    keys=SubscriptionKeyPair(primary="good", secondary="good2"),
                )
            },
        ),
        routes=[
            RouteConfig(
                name="r1", path_prefix="/api", upstream_base_url=_http_url("upstream"), upstream_path_prefix="/api"
            )
        ],
    )

    app = create_app(config=config, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    with TestClient(app) as client:
        resp = client.get(
            "/api/v1/health?subscription-key=good",
            headers={"Authorization": f"Bearer {token}"},
        )
    assert resp.status_code == 200


def test_subscription_key_query_is_ignored_when_header_is_present() -> None:
    """APIM checks the query key only when the subscription header is absent.

    https://learn.microsoft.com/en-us/azure/api-management/api-management-subscriptions
    """
    config = GatewayConfig(
        allow_anonymous=True,
        subscription=SubscriptionConfig(
            required=True,
            subscriptions={
                "demo": Subscription(
                    id="sub1", name="demo", keys=SubscriptionKeyPair(primary="good", secondary="good2")
                )
            },
        ),
        routes=[RouteConfig(name="r1", path_prefix="/api", upstream_base_url=_http_url("upstream"))],
    )
    app = create_app(config=config)

    with TestClient(app) as client:
        resp = client.get("/api/v1/health?subscription-key=good", headers={"Ocp-Apim-Subscription-Key": "wrong"})

    assert resp.status_code == 401
    assert resp.json() == {
        "statusCode": 401,
        "message": "Access denied due to invalid subscription key. Make sure to provide a valid key for an active subscription.",
    }


def test_default_subscription_key_parameter_names_match_apim() -> None:
    """APIM's default subscription key names are fixed unless an API overrides them.

    https://learn.microsoft.com/en-us/azure/api-management/api-management-subscriptions
    """
    config = GatewayConfig()

    assert config.subscription.header_names == ["Ocp-Apim-Subscription-Key"]
    assert config.subscription.query_param_names == ["subscription-key"]


def test_suspended_subscription_returns_401() -> None:
    """Inactive subscriptions use APIM's invalid-key 401 response.

    https://learn.microsoft.com/en-us/azure/api-management/api-management-subscriptions
    """
    issuer = _http_url("issuer.example")
    audience = "api"
    jwks, private_key = _make_rsa_jwks()
    token = _make_token(private_key=private_key, issuer=issuer, audience=audience)

    config = GatewayConfig(
        allow_anonymous=False,
        oidc=OIDCConfig(issuer=issuer, audience=audience, jwks=jwks),
        subscription=SubscriptionConfig(
            required=True,
            subscriptions={
                "demo": Subscription(
                    id="sub1",
                    name="demo",
                    keys=SubscriptionKeyPair(primary="good", secondary="good2"),
                    state=SubscriptionState.Suspended,
                )
            },
        ),
        routes=[
            RouteConfig(
                name="r1", path_prefix="/api", upstream_base_url=_http_url("upstream"), upstream_path_prefix="/api"
            )
        ],
    )
    app = create_app(config=config)
    with TestClient(app) as client:
        resp = client.get(
            "/api/v1/health",
            headers={
                "Authorization": f"Bearer {token}",
                "Ocp-Apim-Subscription-Key": "good",
            },
        )
    assert resp.status_code == 401
    assert resp.json() == {
        "statusCode": 401,
        "message": "Access denied due to invalid subscription key. Make sure to provide a valid key for an active subscription.",
    }
    assert (
        resp.headers["www-authenticate"]
        == 'AzureApiManagementKey realm="http://testserver/api",name="Ocp-Apim-Subscription-Key",type="header"'
    )


def test_backend_basic_auth_is_applied_and_url_is_used() -> None:
    encoded = base64.b64encode(b"u:p").decode("utf-8")

    config = GatewayConfig(
        allow_anonymous=True,
        backends={
            "b1": BackendConfig(
                url=_http_url("upstream"),
                auth_type="basic",
                basic_username="u",
                basic_password="p",
            )
        },
        routes=[
            RouteConfig(
                name="r1",
                path_prefix="/api",
                upstream_base_url=_http_url("ignored"),
                upstream_path_prefix="/api",
                backend="b1",
            )
        ],
    )

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url == httpx.URL(_http_url("upstream/api/health"))
        assert req.headers.get("authorization") == f"Basic {encoded}"
        return httpx.Response(200, json={"ok": True})

    app = create_app(config=config, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    with TestClient(app) as client:
        resp = client.get("/api/health", headers={"Authorization": "Bearer client-token"})
    assert resp.status_code == 200


def test_rate_limit_policy_returns_429_on_second_call() -> None:
    """https://learn.microsoft.com/en-us/azure/api-management/rate-limit-policy"""
    policy = """\
<policies>
  <inbound>
    <rate-limit calls="1" renewal-period="300" />
  </inbound>
  <backend><forward-request /></backend>
  <outbound />
  <on-error />
</policies>
"""

    config = GatewayConfig(
        allow_anonymous=True,
        subscription=SubscriptionConfig(
            required=False,
            subscriptions={
                "s1": Subscription(id="sub1", name="sub1", keys=SubscriptionKeyPair(primary="k", secondary="k2"))
            },
        ),
        routes=[
            RouteConfig(
                name="r1",
                path_prefix="/api",
                upstream_base_url=_http_url("upstream"),
                upstream_path_prefix="/api",
                policies_xml=policy,
            )
        ],
    )

    calls = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={"ok": True})

    app = create_app(config=config, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    with TestClient(app) as client:
        r1 = client.get("/api/health", headers={"Ocp-Apim-Subscription-Key": "k"})
        r2 = client.get("/api/health", headers={"Ocp-Apim-Subscription-Key": "k"})

    assert r1.status_code == 200
    assert r2.status_code == 429
    assert r2.headers["retry-after"] == "300"
    assert r2.json() == {"statusCode": 429, "message": "Rate limit is exceeded. Try again in 300 seconds."}
    assert calls == 1


def test_proxy_injects_identity_headers_and_filters_hop_by_hop() -> None:
    """APIM forwards a supplied subscription header unless a policy removes it.

    https://learn.microsoft.com/en-us/azure/api-management/api-management-subscriptions
    """
    issuer = _http_url("issuer.example")
    audience = "api"
    jwks, private_key = _make_rsa_jwks()
    token = _make_token(private_key=private_key, issuer=issuer, audience=audience)

    config = GatewayConfig(
        allow_anonymous=False,
        inject_simulator_identity_headers=True,
        emit_simulator_response_headers=True,
        oidc=OIDCConfig(issuer=issuer, audience=audience, jwks=jwks),
        products={"p1": ProductConfig(name="p1")},
        subscription=SubscriptionConfig(
            required=True,
            subscriptions={
                "demo": Subscription(
                    id="sub1",
                    name="demo",
                    keys=SubscriptionKeyPair(primary="good", secondary="good2"),
                    products=["p1"],
                )
            },
        ),
        routes=[
            RouteConfig(
                name="r1",
                path_prefix="/api",
                upstream_base_url=_http_url("upstream"),
                upstream_path_prefix="/api",
                product="p1",
            )
        ],
    )

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.headers.get("ocp-apim-subscription-key") == "good"
        assert req.headers.get("x-apim-user-email") == "demo@dev.test"
        assert req.headers.get("x-apim-user-object-id") == "user-123"
        assert req.headers.get("x-ms-client-principal")
        assert req.headers.get("x-user-id") == "sub1"
        assert req.headers.get("x-user-name") == "demo"
        assert req.headers.get("x-apim-products") == "p1"
        return httpx.Response(
            200,
            json={"ok": True},
            headers={
                "connection": "keep-alive",
                "x-upstream": "1",
            },
        )

    app = create_app(config=config, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))

    with TestClient(app) as client:
        resp = client.get(
            "/api/v1/health",
            headers={
                "Authorization": f"Bearer {token}",
                "Ocp-Apim-Subscription-Key": "good",
            },
        )
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}
    assert resp.headers.get("x-apim-simulator") == "apim-simulator"
    assert "connection" not in {k.lower() for k in resp.headers.keys()}


@pytest.mark.contract("ROUTE-VERSION-HEADER")
def test_api_version_set_header_routes_to_correct_version() -> None:
    config = GatewayConfig(
        allow_anonymous=True,
        api_version_sets={
            "vset": ApiVersionSetConfig(
                display_name="Subnet Calc",
                versioning_scheme=ApiVersioningScheme.Header,
                version_header_name="X-Api-Version",
            )
        },
        routes=[
            RouteConfig(
                name="api-v1",
                path_prefix="/api",
                upstream_base_url=_http_url("upstream-v1"),
                upstream_path_prefix="/api",
                api_version_set="vset",
                api_version="v1",
            ),
            RouteConfig(
                name="api-v2",
                path_prefix="/api",
                upstream_base_url=_http_url("upstream-v2"),
                upstream_path_prefix="/api",
                api_version_set="vset",
                api_version="v2",
            ),
        ],
    )

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url == httpx.URL(_http_url("upstream-v2/api/health"))
        return httpx.Response(200, json={"ok": True})

    app = create_app(config=config, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    with TestClient(app) as client:
        resp = client.get("/api/health", headers={"X-Api-Version": "v2"})
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}


@pytest.mark.contract("ROUTE-VERSION-QUERY")
def test_api_version_set_query_routes_to_correct_version() -> None:
    config = GatewayConfig(
        allow_anonymous=True,
        api_version_sets={
            "vset": ApiVersionSetConfig(
                display_name="Subnet Calc",
                versioning_scheme=ApiVersioningScheme.Query,
                version_query_name="api-version",
            )
        },
        routes=[
            RouteConfig(
                name="api-v1",
                path_prefix="/api",
                upstream_base_url=_http_url("upstream-v1"),
                upstream_path_prefix="/api",
                api_version_set="vset",
                api_version="v1",
            ),
            RouteConfig(
                name="api-v2",
                path_prefix="/api",
                upstream_base_url=_http_url("upstream-v2"),
                upstream_path_prefix="/api",
                api_version_set="vset",
                api_version="v2",
            ),
        ],
    )

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url == httpx.URL(_http_url("upstream-v1/api/health?api-version=v1"))
        return httpx.Response(200, json={"ok": True})

    app = create_app(config=config, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    with TestClient(app) as client:
        resp = client.get("/api/health?api-version=v1")
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}


@pytest.mark.contract("ROUTE-VERSION-SEGMENT")
def test_api_version_set_segment_routes_and_strips_version_segment_for_upstream() -> None:
    config = GatewayConfig(
        allow_anonymous=True,
        api_version_sets={
            "vset": ApiVersionSetConfig(
                display_name="Subnet Calc",
                versioning_scheme=ApiVersioningScheme.Segment,
            )
        },
        routes=[
            RouteConfig(
                name="api-v1",
                path_prefix="/api",
                upstream_base_url=_http_url("upstream-v1"),
                upstream_path_prefix="/api",
                api_version_set="vset",
                api_version="v1",
            ),
            RouteConfig(
                name="api-v2",
                path_prefix="/api",
                upstream_base_url=_http_url("upstream-v2"),
                upstream_path_prefix="/api",
                api_version_set="vset",
                api_version="v2",
            ),
        ],
    )

    def handler(req: httpx.Request) -> httpx.Response:
        # External path includes version segment; simulator strips it for upstream stability.
        assert req.url == httpx.URL(_http_url("upstream-v2/api/health"))
        return httpx.Response(200, json={"ok": True})

    app = create_app(config=config, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    with TestClient(app) as client:
        resp = client.get("/api/v2/health")
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}


def test_policy_inbound_set_header_modifies_upstream_request() -> None:
    policy_xml = """\
<policies>
  <inbound>
    <set-header name="x-test" exists-action="override">
      <value>1</value>
    </set-header>
  </inbound>
  <backend><forward-request /></backend>
  <outbound />
  <on-error />
</policies>
"""

    config = GatewayConfig(
        allow_anonymous=True,
        routes=[
            RouteConfig(
                name="r1",
                path_prefix="/api",
                upstream_base_url=_http_url("upstream"),
                upstream_path_prefix="/api",
                policies_xml=policy_xml,
            )
        ],
    )

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.headers.get("x-test") == "1"
        return httpx.Response(200, json={"ok": True})

    app = create_app(config=config, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    with TestClient(app) as client:
        resp = client.get("/api/health")
    assert resp.status_code == 200


def test_policy_inbound_rewrite_uri_modifies_upstream_path() -> None:
    policy_xml = """\
<policies>
  <inbound>
    <rewrite-uri template="/api/v1/other" />
  </inbound>
  <backend><forward-request /></backend>
  <outbound />
  <on-error />
</policies>
"""

    config = GatewayConfig(
        allow_anonymous=True,
        routes=[
            RouteConfig(
                name="r1",
                path_prefix="/api",
                upstream_base_url=_http_url("upstream"),
                upstream_path_prefix="/api",
                policies_xml=policy_xml,
            )
        ],
    )

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url == httpx.URL(_http_url("upstream/api/v1/other"))
        return httpx.Response(200, json={"ok": True})

    app = create_app(config=config, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    with TestClient(app) as client:
        resp = client.get("/api/health")
    assert resp.status_code == 200


def test_policy_choose_when_selects_branch() -> None:
    policy_xml = """\
<policies>
  <inbound>
    <choose>
      <when condition='@(context.Request.Headers.GetValueOrDefault("X-Debug", "") == "1")'>
        <set-header name="x-mode" exists-action="override"><value>debug</value></set-header>
      </when>
      <otherwise>
        <set-header name="x-mode" exists-action="override"><value>normal</value></set-header>
      </otherwise>
    </choose>
  </inbound>
  <backend><forward-request /></backend>
  <outbound />
  <on-error />
</policies>
"""

    config = GatewayConfig(
        allow_anonymous=True,
        routes=[
            RouteConfig(
                name="r1",
                path_prefix="/api",
                upstream_base_url=_http_url("upstream"),
                upstream_path_prefix="/api",
                policies_xml=policy_xml,
            )
        ],
    )

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.headers.get("x-mode") == "debug"
        return httpx.Response(200, json={"ok": True})

    app = create_app(config=config, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    with TestClient(app) as client:
        resp = client.get("/api/health", headers={"X-Debug": "1"})
    assert resp.status_code == 200


def test_policy_return_response_short_circuits_upstream() -> None:
    policy_xml = """\
<policies>
  <inbound>
    <return-response>
      <set-status code="418" reason="teapot" />
      <set-header name="content-type" exists-action="override"><value>text/plain</value></set-header>
      <body>nope</body>
    </return-response>
  </inbound>
  <backend><forward-request /></backend>
  <outbound />
  <on-error />
</policies>
"""

    config = GatewayConfig(
        allow_anonymous=True,
        routes=[
            RouteConfig(
                name="r1",
                path_prefix="/api",
                upstream_base_url=_http_url("upstream"),
                upstream_path_prefix="/api",
                policies_xml=policy_xml,
            )
        ],
    )

    def handler(_: httpx.Request) -> httpx.Response:
        raise AssertionError("Upstream should not be called when return-response triggers")

    app = create_app(config=config, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    with TestClient(app) as client:
        resp = client.get("/api/health")
    assert resp.status_code == 418
    assert resp.text == "nope"


def test_policy_backend_return_response_short_circuits_upstream() -> None:
    policy_xml = """\
<policies>
  <inbound />
  <backend>
    <return-response>
      <set-status code="503" reason="backend-down" />
      <set-header name="content-type" exists-action="override"><value>text/plain</value></set-header>
      <body>backend nope</body>
    </return-response>
  </backend>
  <outbound />
  <on-error />
</policies>
"""

    config = GatewayConfig(
        allow_anonymous=True,
        trace_enabled=True,
        trace_allow_unauthenticated=True,
        routes=[
            RouteConfig(
                name="r1",
                path_prefix="/api",
                upstream_base_url=_http_url("upstream"),
                upstream_path_prefix="/api",
                policies_xml=policy_xml,
            )
        ],
    )

    def handler(_: httpx.Request) -> httpx.Response:
        raise AssertionError("Upstream should not be called when backend return-response triggers")

    app = create_app(config=config, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    with TestClient(app) as client:
        resp = client.get("/api/health", headers={"x-apim-trace": "true"})

    assert resp.status_code == 503
    assert resp.text == "backend nope"


def test_full_model_operation_method_routing() -> None:
    config = GatewayConfig(
        allow_anonymous=True,
        apis={
            "api": ApiConfig(
                subscription_required=False,
                name="api",
                path="api",
                upstream_base_url=_http_url("unused"),
                operations={
                    "get": OperationConfig(
                        name="get-health",
                        method="GET",
                        url_template="/health",
                        upstream_base_url=_http_url("upstream-get"),
                    ),
                    "post": OperationConfig(
                        name="post-health",
                        method="POST",
                        url_template="/health",
                        upstream_base_url=_http_url("upstream-post"),
                    ),
                },
            )
        },
    )

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "GET":
            assert req.url.host == "upstream-get"
            assert req.url.path == "/health"
        elif req.method == "POST":
            assert req.url.host == "upstream-post"
            assert req.url.path == "/health"
        else:
            raise AssertionError(f"Unexpected method {req.method}")
        return httpx.Response(200, json={"ok": True})

    app = create_app(config=config, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    with TestClient(app) as client:
        assert client.get("/api/health").status_code == 200
        assert client.post("/api/health").status_code == 200


def test_full_model_api_and_operation_policies_stack() -> None:
    """A child scope inherits its parent only at an explicit base marker.

    https://learn.microsoft.com/en-us/azure/api-management/set-edit-policies
    """
    api_policy = """\
<policies>
  <inbound>
    <set-header name="x-api" exists-action="override"><value>1</value></set-header>
  </inbound>
  <backend><forward-request /></backend>
  <outbound />
  <on-error />
</policies>
"""
    op_policy = """\
<policies>
  <inbound>
    <set-header name="x-op" exists-action="override"><value>1</value></set-header>
    <base />
  </inbound>
  <backend><forward-request /></backend>
  <outbound />
  <on-error />
</policies>
"""

    config = GatewayConfig(
        allow_anonymous=True,
        apis={
            "api": ApiConfig(
                subscription_required=False,
                name="api",
                path="api",
                upstream_base_url=_http_url("upstream"),
                policies_xml=api_policy,
                operations={
                    "get": OperationConfig(
                        name="health",
                        method="GET",
                        url_template="/health",
                        policies_xml=op_policy,
                    )
                },
            )
        },
    )

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.headers.get("x-api") == "1"
        assert req.headers.get("x-op") == "1"
        return httpx.Response(200, json={"ok": True})

    app = create_app(config=config, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    with TestClient(app) as client:
        resp = client.get("/api/health")
    assert resp.status_code == 200


def test_route_authz_requires_scope() -> None:
    issuer = _http_url("issuer.example")
    audience = "api"
    jwks, private_key = _make_rsa_jwks()
    token = _make_token(private_key=private_key, issuer=issuer, audience=audience, extra_claims={"scope": "read"})

    config = GatewayConfig(
        allow_anonymous=False,
        oidc=OIDCConfig(issuer=issuer, audience=audience, jwks=jwks),
        products={"p1": ProductConfig(name="p1")},
        subscription=SubscriptionConfig(
            required=True,
            subscriptions={
                "demo": Subscription(
                    id="sub1",
                    name="demo",
                    keys=SubscriptionKeyPair(primary="good", secondary="good2"),
                    products=["p1"],
                )
            },
        ),
        routes=[
            RouteConfig(
                name="r1",
                path_prefix="/api",
                upstream_base_url=_http_url("upstream"),
                upstream_path_prefix="/api",
                product="p1",
                authz=RouteAuthzConfig(required_scopes=["read"]),
            )
        ],
    )

    app = create_app(
        config=config,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"ok": True}))),
    )
    with TestClient(app) as client:
        resp = client.get(
            "/api/v1/health",
            headers={
                "Authorization": f"Bearer {token}",
                "Ocp-Apim-Subscription-Key": "good",
            },
        )
    assert resp.status_code == 200


def test_route_authz_missing_scope_returns_403() -> None:
    """Simulator-only scope checks retain 403 with the APIM gateway envelope.

    https://learn.microsoft.com/en-us/azure/api-management/api-management-error-handling-policies
    """
    issuer = _http_url("issuer.example")
    audience = "api"
    jwks, private_key = _make_rsa_jwks()
    token = _make_token(private_key=private_key, issuer=issuer, audience=audience, extra_claims={"scope": "write"})

    config = GatewayConfig(
        allow_anonymous=False,
        oidc=OIDCConfig(issuer=issuer, audience=audience, jwks=jwks),
        products={"p1": ProductConfig(name="p1")},
        subscription=SubscriptionConfig(
            required=True,
            subscriptions={
                "demo": Subscription(
                    id="sub1",
                    name="demo",
                    keys=SubscriptionKeyPair(primary="good", secondary="good2"),
                    products=["p1"],
                )
            },
        ),
        routes=[
            RouteConfig(
                name="r1",
                path_prefix="/api",
                upstream_base_url=_http_url("upstream"),
                upstream_path_prefix="/api",
                product="p1",
                authz=RouteAuthzConfig(required_scopes=["read"]),
            )
        ],
    )

    def handler(_: httpx.Request) -> httpx.Response:
        raise AssertionError("Upstream should not be called when authz fails")

    app = create_app(config=config, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    with TestClient(app) as client:
        resp = client.get(
            "/api/v1/health",
            headers={
                "Authorization": f"Bearer {token}",
                "Ocp-Apim-Subscription-Key": "good",
            },
        )
    assert resp.status_code == 403
    assert resp.json() == {"statusCode": 403, "message": "Missing required scope"}


def test_route_authz_requires_claim() -> None:
    issuer = _http_url("issuer.example")
    audience = "api"
    jwks, private_key = _make_rsa_jwks()
    token = _make_token(
        private_key=private_key,
        issuer=issuer,
        audience=audience,
        extra_claims={"tenant": "t1"},
    )

    config = GatewayConfig(
        allow_anonymous=False,
        oidc=OIDCConfig(issuer=issuer, audience=audience, jwks=jwks),
        products={"p1": ProductConfig(name="p1")},
        subscription=SubscriptionConfig(
            required=True,
            subscriptions={
                "demo": Subscription(
                    id="sub1",
                    name="demo",
                    keys=SubscriptionKeyPair(primary="good", secondary="good2"),
                    products=["p1"],
                )
            },
        ),
        routes=[
            RouteConfig(
                name="r1",
                path_prefix="/api",
                upstream_base_url=_http_url("upstream"),
                upstream_path_prefix="/api",
                product="p1",
                authz=RouteAuthzConfig(required_claims={"tenant": "t1"}),
            )
        ],
    )

    app = create_app(
        config=config,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"ok": True}))),
    )
    with TestClient(app) as client:
        resp = client.get(
            "/api/v1/health",
            headers={
                "Authorization": f"Bearer {token}",
                "Ocp-Apim-Subscription-Key": "good",
            },
        )
    assert resp.status_code == 200


def test_route_authz_missing_claim_returns_403() -> None:
    """Simulator-only claim checks retain 403 with the APIM gateway envelope.

    https://learn.microsoft.com/en-us/azure/api-management/api-management-error-handling-policies
    """
    issuer = _http_url("issuer.example")
    audience = "api"
    jwks, private_key = _make_rsa_jwks()
    token = _make_token(private_key=private_key, issuer=issuer, audience=audience)

    config = GatewayConfig(
        allow_anonymous=False,
        oidc=OIDCConfig(issuer=issuer, audience=audience, jwks=jwks),
        products={"p1": ProductConfig(name="p1")},
        subscription=SubscriptionConfig(
            required=True,
            subscriptions={
                "demo": Subscription(
                    id="sub1",
                    name="demo",
                    keys=SubscriptionKeyPair(primary="good", secondary="good2"),
                    products=["p1"],
                )
            },
        ),
        routes=[
            RouteConfig(
                name="r1",
                path_prefix="/api",
                upstream_base_url=_http_url("upstream"),
                upstream_path_prefix="/api",
                product="p1",
                authz=RouteAuthzConfig(required_claims={"tenant": "t1"}),
            )
        ],
    )

    def handler(_: httpx.Request) -> httpx.Response:
        raise AssertionError("Upstream should not be called when authz fails")

    app = create_app(config=config, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    with TestClient(app) as client:
        resp = client.get(
            "/api/v1/health",
            headers={
                "Authorization": f"Bearer {token}",
                "Ocp-Apim-Subscription-Key": "good",
            },
        )
    assert resp.status_code == 403
    assert resp.json() == {"statusCode": 403, "message": "Missing required claim"}


def test_route_authz_requires_role() -> None:
    issuer = _http_url("issuer.example")
    audience = "api"
    jwks, private_key = _make_rsa_jwks()
    token = _make_token(
        private_key=private_key,
        issuer=issuer,
        audience=audience,
        extra_claims={"realm_access": {"roles": ["admin"]}},
    )

    config = GatewayConfig(
        allow_anonymous=False,
        oidc=OIDCConfig(issuer=issuer, audience=audience, jwks=jwks),
        products={"p1": ProductConfig(name="p1")},
        subscription=SubscriptionConfig(
            required=True,
            subscriptions={
                "demo": Subscription(
                    id="sub1",
                    name="demo",
                    keys=SubscriptionKeyPair(primary="good", secondary="good2"),
                    products=["p1"],
                )
            },
        ),
        routes=[
            RouteConfig(
                name="r1",
                path_prefix="/api",
                upstream_base_url=_http_url("upstream"),
                upstream_path_prefix="/api",
                product="p1",
                authz=RouteAuthzConfig(required_roles=["admin"]),
            )
        ],
    )

    app = create_app(
        config=config,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"ok": True}))),
    )
    with TestClient(app) as client:
        resp = client.get(
            "/api/v1/health",
            headers={
                "Authorization": f"Bearer {token}",
                "Ocp-Apim-Subscription-Key": "good",
            },
        )
    assert resp.status_code == 200


def test_route_authz_missing_role_returns_403() -> None:
    """Simulator-only role checks retain 403 with the APIM gateway envelope.

    https://learn.microsoft.com/en-us/azure/api-management/api-management-error-handling-policies
    """
    issuer = _http_url("issuer.example")
    audience = "api"
    jwks, private_key = _make_rsa_jwks()
    token = _make_token(private_key=private_key, issuer=issuer, audience=audience)

    config = GatewayConfig(
        allow_anonymous=False,
        oidc=OIDCConfig(issuer=issuer, audience=audience, jwks=jwks),
        products={"p1": ProductConfig(name="p1")},
        subscription=SubscriptionConfig(
            required=True,
            subscriptions={
                "demo": Subscription(
                    id="sub1",
                    name="demo",
                    keys=SubscriptionKeyPair(primary="good", secondary="good2"),
                    products=["p1"],
                )
            },
        ),
        routes=[
            RouteConfig(
                name="r1",
                path_prefix="/api",
                upstream_base_url=_http_url("upstream"),
                upstream_path_prefix="/api",
                product="p1",
                authz=RouteAuthzConfig(required_roles=["admin"]),
            )
        ],
    )

    def handler(_: httpx.Request) -> httpx.Response:
        raise AssertionError("Upstream should not be called when authz fails")

    app = create_app(config=config, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    with TestClient(app) as client:
        resp = client.get(
            "/api/v1/health",
            headers={
                "Authorization": f"Bearer {token}",
                "Ocp-Apim-Subscription-Key": "good",
            },
        )
    assert resp.status_code == 403
    assert resp.json() == {"statusCode": 403, "message": "Missing required role"}


def test_secondary_subscription_key_works() -> None:
    issuer = _http_url("issuer.example")
    audience = "api"
    jwks, private_key = _make_rsa_jwks()
    token = _make_token(private_key=private_key, issuer=issuer, audience=audience)

    config = GatewayConfig(
        allow_anonymous=False,
        oidc=OIDCConfig(issuer=issuer, audience=audience, jwks=jwks),
        products={"p1": ProductConfig(name="p1")},
        subscription=SubscriptionConfig(
            required=True,
            subscriptions={
                "demo": Subscription(
                    id="sub1",
                    name="demo",
                    keys=SubscriptionKeyPair(primary="good", secondary="good2"),
                    products=["p1"],
                )
            },
        ),
        routes=[
            RouteConfig(
                name="r1",
                path_prefix="/api",
                upstream_base_url=_http_url("upstream"),
                upstream_path_prefix="/api",
                product="p1",
            )
        ],
    )

    app = create_app(
        config=config, http_client=httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200)))
    )
    with TestClient(app) as client:
        resp = client.get(
            "/api/v1/health",
            headers={
                "Authorization": f"Bearer {token}",
                "Ocp-Apim-Subscription-Key": "good2",
            },
        )
    assert resp.status_code == 200


@pytest.mark.contract("AUTH-PRODUCT-GRANT")
def test_product_access_denied_without_product_grant() -> None:
    """A key outside the API's product scope is APIM's invalid-key 401.

    https://learn.microsoft.com/en-us/azure/api-management/api-management-subscriptions
    """
    issuer = _http_url("issuer.example")
    audience = "api"
    jwks, private_key = _make_rsa_jwks()
    token = _make_token(private_key=private_key, issuer=issuer, audience=audience)

    config = GatewayConfig(
        allow_anonymous=False,
        oidc=OIDCConfig(issuer=issuer, audience=audience, jwks=jwks),
        products={"p1": ProductConfig(name="p1")},
        subscription=SubscriptionConfig(
            required=True,
            subscriptions={
                "demo": Subscription(
                    id="sub1",
                    name="demo",
                    keys=SubscriptionKeyPair(primary="good", secondary="good2"),
                    products=[],
                )
            },
        ),
        routes=[
            RouteConfig(
                name="r1",
                path_prefix="/api",
                upstream_base_url=_http_url("upstream"),
                upstream_path_prefix="/api",
                product="p1",
            )
        ],
    )

    app = create_app(
        config=config, http_client=httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200)))
    )
    with TestClient(app) as client:
        resp = client.get(
            "/api/v1/health",
            headers={
                "Authorization": f"Bearer {token}",
                "Ocp-Apim-Subscription-Key": "good",
            },
        )
    assert resp.status_code == 401
    assert resp.json() == {
        "statusCode": 401,
        "message": "Access denied due to invalid subscription key. Make sure to provide a valid key for an active subscription.",
    }
    assert (
        resp.headers["www-authenticate"]
        == 'AzureApiManagementKey realm="http://testserver/api",name="Ocp-Apim-Subscription-Key",type="header"'
    )


def _product_gate_config(
    *,
    issuer: str,
    audience: str,
    jwks: dict[str, Any],
    products: dict[str, ProductConfig],
    subscription_products: list[str],
    route_products: list[str],
) -> GatewayConfig:
    return GatewayConfig(
        allow_anonymous=False,
        oidc=OIDCConfig(issuer=issuer, audience=audience, jwks=jwks),
        products=products,
        subscription=SubscriptionConfig(
            required=True,
            subscriptions={
                "demo": Subscription(
                    id="sub1",
                    name="demo",
                    keys=SubscriptionKeyPair(primary="good", secondary="good2"),
                    products=subscription_products,
                )
            },
        ),
        routes=[
            RouteConfig(
                name="r1",
                path_prefix="/api",
                upstream_base_url=_http_url("upstream"),
                upstream_path_prefix="/api",
                products=route_products,
            )
        ],
    )


@pytest.mark.contract("AUTH-PRODUCT-PUBLISH-STATE")
def test_unpublished_product_allows_access_with_valid_subscription() -> None:
    """An unpublished product remains accessible through the gateway.

    https://learn.microsoft.com/en-us/azure/api-management/api-management-howto-add-products
    """
    issuer = _http_url("issuer.example")
    audience = "api"
    jwks, private_key = _make_rsa_jwks()
    token = _make_token(private_key=private_key, issuer=issuer, audience=audience)

    config = _product_gate_config(
        issuer=issuer,
        audience=audience,
        jwks=jwks,
        products={
            "p1": ProductConfig(
                name="p1",
                state=ProductState.NotPublished,
                policies_xml="""\
<policies>
  <inbound>
    <set-header name="x-product" exists-action="override"><value>unpublished-product</value></set-header>
  </inbound>
  <backend><forward-request /></backend>
  <outbound />
  <on-error />
</policies>
""",
            )
        },
        subscription_products=["p1"],
        route_products=["p1"],
    )

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.headers.get("x-product") == "unpublished-product"
        return httpx.Response(200)

    app = create_app(config=config, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    with TestClient(app) as client:
        resp = client.get(
            "/api/v1/health",
            headers={
                "Authorization": f"Bearer {token}",
                "Ocp-Apim-Subscription-Key": "good",
            },
        )
    assert resp.status_code == 200


@pytest.mark.contract("AUTH-PRODUCT-PUBLISH-STATE")
def test_grant_on_unpublished_product_authorizes_mixed_product_route() -> None:
    """A valid grant works when an API is associated with mixed product states.

    https://learn.microsoft.com/en-us/azure/api-management/api-management-howto-add-products
    """
    issuer = _http_url("issuer.example")
    audience = "api"
    jwks, private_key = _make_rsa_jwks()
    token = _make_token(private_key=private_key, issuer=issuer, audience=audience)

    config = _product_gate_config(
        issuer=issuer,
        audience=audience,
        jwks=jwks,
        products={
            "p1": ProductConfig(name="p1"),
            "p2": ProductConfig(name="p2", state=ProductState.NotPublished),
        },
        subscription_products=["p2"],
        route_products=["p1", "p2"],
    )

    app = create_app(
        config=config, http_client=httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200)))
    )
    with TestClient(app) as client:
        resp = client.get(
            "/api/v1/health",
            headers={
                "Authorization": f"Bearer {token}",
                "Ocp-Apim-Subscription-Key": "good",
            },
        )
    assert resp.status_code == 200


@pytest.mark.contract("AUTH-PRODUCT-PUBLISH-STATE")
def test_published_product_still_authorizes_when_sibling_is_unpublished() -> None:
    issuer = _http_url("issuer.example")
    audience = "api"
    jwks, private_key = _make_rsa_jwks()
    token = _make_token(private_key=private_key, issuer=issuer, audience=audience)

    config = _product_gate_config(
        issuer=issuer,
        audience=audience,
        jwks=jwks,
        products={
            "p1": ProductConfig(name="p1"),
            "p2": ProductConfig(name="p2", state=ProductState.NotPublished),
        },
        subscription_products=["p1"],
        route_products=["p1", "p2"],
    )

    app = create_app(
        config=config, http_client=httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200)))
    )
    with TestClient(app) as client:
        resp = client.get(
            "/api/v1/health",
            headers={
                "Authorization": f"Bearer {token}",
                "Ocp-Apim-Subscription-Key": "good",
            },
        )
    assert resp.status_code == 200


@pytest.mark.contract("AUTH-SUBSCRIPTION-LIFECYCLE")
def test_submitted_subscription_key_is_rejected_until_approved_via_management_plane() -> None:
    """All inactive subscription states use APIM's invalid-key 401 response.

    https://learn.microsoft.com/en-us/azure/api-management/api-management-subscriptions
    """
    issuer = _http_url("issuer.example")
    audience = "api"
    jwks, private_key = _make_rsa_jwks()
    token = _make_token(private_key=private_key, issuer=issuer, audience=audience)

    config = GatewayConfig(
        allow_anonymous=False,
        oidc=OIDCConfig(issuer=issuer, audience=audience, jwks=jwks),
        control_plane=ControlPlaneConfig(enabled=True),
        products={"p1": ProductConfig(name="p1", approval_required=True)},
        subscription=SubscriptionConfig(
            required=True,
            subscriptions={
                "demo": Subscription(
                    id="sub1",
                    name="demo",
                    keys=SubscriptionKeyPair(primary="good", secondary="good2"),
                    state=SubscriptionState.Submitted,
                    products=["p1"],
                )
            },
        ),
        routes=[
            RouteConfig(
                name="r1",
                path_prefix="/api",
                upstream_base_url=_http_url("upstream"),
                upstream_path_prefix="/api",
                products=["p1"],
            )
        ],
    )

    app = create_app(
        config=config, http_client=httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200)))
    )
    with TestClient(app) as client:
        pending = client.get(
            "/api/v1/health",
            headers={
                "Authorization": f"Bearer {token}",
                "Ocp-Apim-Subscription-Key": "good",
            },
        )
        assert pending.status_code == 401
        assert pending.json() == {
            "statusCode": 401,
            "message": "Access denied due to invalid subscription key. Make sure to provide a valid key for an active subscription.",
        }

        approved = client.patch(
            "/apim/management/subscriptions/sub1",
            json={"state": "active"},
            headers=OPERATOR,
        )
        assert approved.status_code == 200
        assert approved.json()["state"] == "active"

        resp = client.get(
            "/api/v1/health",
            headers={
                "Authorization": f"Bearer {token}",
                "Ocp-Apim-Subscription-Key": "good",
            },
        )
        assert resp.status_code == 200

        suspended = client.patch(
            "/apim/management/subscriptions/sub1",
            json={"state": "suspended"},
            headers=OPERATOR,
        )
        assert suspended.status_code == 200

        denied = client.get(
            "/api/v1/health",
            headers={
                "Authorization": f"Bearer {token}",
                "Ocp-Apim-Subscription-Key": "good",
            },
        )
        assert denied.status_code == 401
        assert denied.json() == {
            "statusCode": 401,
            "message": "Access denied due to invalid subscription key. Make sure to provide a valid key for an active subscription.",
        }


def test_rotate_subscription_key_updates_gateway_lookup() -> None:
    issuer = _http_url("issuer.example")
    audience = "api"
    jwks, private_key = _make_rsa_jwks()
    token = _make_token(private_key=private_key, issuer=issuer, audience=audience)

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True})

    config = GatewayConfig(
        allow_anonymous=False,
        oidc=OIDCConfig(issuer=issuer, audience=audience, jwks=jwks),
        products={"p1": ProductConfig(name="p1")},
        subscription=SubscriptionConfig(
            required=True,
            subscriptions={
                "demo": Subscription(
                    id="sub1",
                    name="demo",
                    keys=SubscriptionKeyPair(primary="good", secondary="good2"),
                    products=["p1"],
                )
            },
        ),
        control_plane=ControlPlaneConfig(enabled=True),
        routes=[
            RouteConfig(
                name="r1",
                path_prefix="/api",
                upstream_base_url=_http_url("upstream"),
                upstream_path_prefix="/api",
                product="p1",
            )
        ],
    )

    app = create_app(config=config, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    with TestClient(app) as client:
        rotated = client.post(
            "/apim/management/subscriptions/sub1/rotate?key=secondary",
            headers=OPERATOR,
        )
        assert rotated.status_code == 200
        new_key = rotated.json()["new_key"]
        again = client.post("/apim/management/subscriptions/sub1/rotate?key=secondary", headers=OPERATOR)
        old_key, new_key = new_key, again.json()["new_key"]
        refused = client.get(
            "/api/v1/health", headers={"Authorization": f"Bearer {token}", "Ocp-Apim-Subscription-Key": old_key}
        )
        assert refused.status_code == 401

        resp = client.get(
            "/api/v1/health",
            headers={
                "Authorization": f"Bearer {token}",
                "Ocp-Apim-Subscription-Key": new_key,
            },
        )
        assert resp.status_code == 200


@pytest.mark.contract("MGMT-SIGNED-TOKEN")
def test_management_plane_requires_a_signed_token() -> None:
    config = GatewayConfig(
        allow_anonymous=True,
        control_plane=ControlPlaneConfig(enabled=True),
        routes=[
            RouteConfig(
                name="r1",
                path_prefix="/api",
                upstream_base_url=_http_url("upstream"),
                upstream_path_prefix="/api",
            )
        ],
    )
    app = create_app(config=config)
    with TestClient(app) as client:
        resp = client.get("/apim/management/status")
        assert resp.status_code == 401
        assert resp.json() == {"detail": "A signed bearer token is required"}

        ok = client.get("/apim/management/status", headers=OPERATOR)
        assert ok.status_code == 200


def test_shipped_example_configs_enable_management_plane(monkeypatch: pytest.MonkeyPatch) -> None:
    root = Path(__file__).resolve().parents[1]
    example_paths = [
        root / "examples" / "basic.json",
        root / "examples" / "mcp" / "http.json",
        root / "examples" / "oidc" / "keycloak.json",
    ]

    for path in example_paths:
        # load_config reads the fragment files an example keeps beside its config.
        monkeypatch.setenv("APIM_CONFIG_PATH", str(path))
        cfg = load_config()
        app = create_app(config=cfg)
        with TestClient(app) as client:
            resp = client.get("/apim/management/status", headers=OPERATOR)
        assert resp.status_code == 200, path.name


def test_management_plane_rotate_subscription_key_updates_gateway_lookup() -> None:
    issuer = _http_url("issuer.example")
    audience = "api"
    jwks, private_key = _make_rsa_jwks()
    token = _make_token(private_key=private_key, issuer=issuer, audience=audience)

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True})

    config = GatewayConfig(
        allow_anonymous=False,
        oidc=OIDCConfig(issuer=issuer, audience=audience, jwks=jwks),
        control_plane=ControlPlaneConfig(enabled=True),
        products={"p1": ProductConfig(name="p1")},
        subscription=SubscriptionConfig(
            required=True,
            subscriptions={
                "sub1": Subscription(
                    id="sub1",
                    name="demo",
                    keys=SubscriptionKeyPair(primary="good", secondary="good2"),
                    products=["p1"],
                )
            },
        ),
        routes=[
            RouteConfig(
                name="r1",
                path_prefix="/api",
                upstream_base_url=_http_url("upstream"),
                upstream_path_prefix="/api",
                product="p1",
            )
        ],
    )

    app = create_app(config=config, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    with TestClient(app) as client:
        rotated = client.post(
            "/apim/management/subscriptions/sub1/rotate?key=secondary",
            headers=OPERATOR,
        )
        assert rotated.status_code == 200
        new_key = rotated.json()["new_key"]

        resp = client.get(
            "/api/v1/health",
            headers={
                "Authorization": f"Bearer {token}",
                "Ocp-Apim-Subscription-Key": new_key,
            },
        )
        assert resp.status_code == 200


def test_trace_payload_captures_forwarded_headers() -> None:
    config = GatewayConfig(
        network_security={"allow_simulated_forwarded_headers": True},
        allow_anonymous=True,
        trace_enabled=True,
        trace_allow_unauthenticated=True,
        proxy_streaming=False,
        routes=[
            RouteConfig(
                name="r1", path_prefix="/api", upstream_base_url=_http_url("upstream"), upstream_path_prefix="/api"
            )
        ],
    )

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True})

    app = create_app(config=config, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    with TestClient(app) as client:
        resp = client.get(
            "/api/health",
            headers={
                "Host": "apim.localtest.me:9443",
                "X-Forwarded-Host": "apim.localtest.me",
                "X-Forwarded-Proto": "https",
                "X-Forwarded-For": "203.0.113.10, 10.0.0.5",
                "x-apim-trace": "true",
            },
        )
        trace = client.get(f"/apim/trace/{resp.headers['x-apim-trace-id']}")

    assert resp.status_code == 200
    assert trace.status_code == 200
    payload = trace.json()
    assert payload["incoming_host"] == "apim.localtest.me:9443"
    assert payload["forwarded_host"] == "apim.localtest.me"
    assert payload["forwarded_proto"] == "https"
    assert payload["forwarded_for"] == "203.0.113.10, 10.0.0.5"
    assert payload["client_ip"] == "203.0.113.10"
    assert payload["upstream_url"] == _http_url("upstream/api/health")


@pytest.mark.contract("MGMT-SUMMARY")
def test_management_summary_lists_routes_and_gateway_scope() -> None:
    app = create_app(
        config=GatewayConfig(
            allow_anonymous=True,
            control_plane=ControlPlaneConfig(enabled=True),
            routes=[
                RouteConfig(
                    name="r1",
                    path_prefix="/api",
                    upstream_base_url=_http_url("upstream"),
                    upstream_path_prefix="/api",
                )
            ],
        )
    )

    with TestClient(app) as client:
        resp = client.get("/apim/management/summary", headers=OPERATOR)

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["gateway_policy_scope"] == {"scope_type": "gateway", "scope_name": "gateway"}
    assert payload["routes"][0]["name"] == "r1"
    assert payload["routes"][0]["policy_scope"] == {"scope_type": "route", "scope_name": "r1"}


@pytest.mark.contract("MGMT-RESOURCE-COLLECTIONS")
def test_management_resource_collections_expose_service_scoped_ids() -> None:
    app = create_app(
        config=GatewayConfig(
            service={"name": "team-sim", "display_name": "Team Simulator"},
            allow_anonymous=True,
            control_plane=ControlPlaneConfig(enabled=True),
            products={
                "starter": ProductConfig(
                    name="Starter", require_subscription=True, groups=["admins"], tags=["featured"]
                )
            },
            subscription=SubscriptionConfig(
                required=True,
                subscriptions={
                    "starter-dev": Subscription(
                        id="sub-starter-dev",
                        name="starter-dev",
                        keys=SubscriptionKeyPair(primary="starter-primary", secondary="starter-secondary"),
                        products=["starter"],
                    )
                },
            ),
            named_values={"backend-secret": NamedValueConfig(value="super-secret-token", secret=True)},
            loggers={
                "appinsights": LoggerConfig(
                    logger_type="application_insights",
                    application_insights=LoggerApplicationInsightsConfig(
                        instrumentation_key="ikey-secret",
                        connection_string="InstrumentationKey=ikey-secret;IngestionEndpoint=https://example.test/",
                    ),
                )
            },
            diagnostics={
                "applicationinsights": DiagnosticConfig(
                    identifier="applicationinsights",
                    logger_id="appinsights",
                    sampling_percentage=5.0,
                    verbosity="verbose",
                    frontend_request=DiagnosticHttpMessageConfig(
                        body_bytes=32,
                        headers_to_log=["content-type"],
                        data_masking=DiagnosticDataMaskingConfig(
                            headers=[DiagnosticMaskingRuleConfig(mode="Mask", value="authorization")]
                        ),
                    ),
                )
            },
            backends={"hello-backend": BackendConfig(url=_http_url("upstream"))},
            api_version_sets={
                "public": ApiVersionSetConfig(
                    display_name="Public",
                    versioning_scheme=ApiVersioningScheme.Header,
                    version_header_name="x-api-version",
                )
            },
            policy_fragments={
                "inject-stage": '<set-header name="x-stage" exists-action="override"><value>prod</value></set-header>'
            },
            users={"dev-1": UserConfig(id="dev-1", email="dev@example.com", name="Dev One")},
            groups={"admins": GroupConfig(id="admins", name="Admins", users=["dev-1"])},
            tags={"featured": TagConfig(display_name="Featured")},
            apis={
                "hello": ApiConfig(
                    subscription_required=False,
                    name="hello",
                    path="hello",
                    upstream_base_url=_http_url("upstream"),
                    products=["starter"],
                    api_version_set="public",
                    revision="2",
                    revision_description="Current revision",
                    source_api_id="service/team-sim/apis/hello;rev=1",
                    is_current=True,
                    is_online=True,
                    tags=["featured"],
                    operations={
                        "getHello": OperationConfig(
                            name="getHello",
                            method="GET",
                            url_template="/hello",
                            tags=["featured"],
                        )
                    },
                    revisions={
                        "1": ApiRevisionConfig(
                            revision="1", description="Initial revision", is_current=False, is_online=False
                        ),
                        "2": ApiRevisionConfig(
                            revision="2",
                            description="Current revision",
                            is_current=True,
                            is_online=True,
                            source_api_id="service/team-sim/apis/hello;rev=1",
                        ),
                    },
                    releases={
                        "public": ApiReleaseConfig(
                            name="public",
                            api_id="service/team-sim/apis/hello;rev=2",
                            notes="Shipped publicly",
                            revision="2",
                        )
                    },
                )
            },
        )
    )

    with TestClient(app) as client:
        headers = OPERATOR
        service = client.get("/apim/management/service", headers=headers)
        summary = client.get("/apim/management/summary", headers=headers)
        apis = client.get("/apim/management/apis", headers=headers)
        operations = client.get("/apim/management/operations", headers=headers)
        products = client.get("/apim/management/products", headers=headers)
        subscriptions = client.get("/apim/management/subscriptions", headers=headers)
        backends = client.get("/apim/management/backends", headers=headers)
        named_values = client.get("/apim/management/named-values", headers=headers)
        loggers = client.get("/apim/management/loggers", headers=headers)
        diagnostics = client.get("/apim/management/diagnostics", headers=headers)
        version_sets = client.get("/apim/management/api-version-sets", headers=headers)
        fragments = client.get("/apim/management/policy-fragments", headers=headers)
        users = client.get("/apim/management/users", headers=headers)
        groups = client.get("/apim/management/groups", headers=headers)
        group_users = client.get("/apim/management/groups/admins/users", headers=headers)
        tags = client.get("/apim/management/tags", headers=headers)
        api_tags = client.get("/apim/management/apis/hello/tags", headers=headers)
        api_revisions = client.get("/apim/management/apis/hello/revisions", headers=headers)
        api_releases = client.get("/apim/management/apis/hello/releases", headers=headers)
        operation_tags = client.get("/apim/management/apis/hello/operations/getHello/tags", headers=headers)
        product_tags = client.get("/apim/management/products/starter/tags", headers=headers)
        product_groups = client.get("/apim/management/products/starter/groups", headers=headers)

    assert service.status_code == 200
    assert service.json()["id"] == "service/team-sim"
    assert service.json()["counts"]["apis"] == 1
    assert service.json()["counts"]["operations"] == 1
    assert service.json()["counts"]["api_revisions"] == 2
    assert service.json()["counts"]["api_releases"] == 1
    assert service.json()["counts"]["loggers"] == 1
    assert service.json()["counts"]["diagnostics"] == 1
    assert service.json()["counts"]["tags"] == 1
    assert service.json()["counts"]["recent_traces"] == 0

    assert summary.status_code == 200
    assert summary.json()["service"]["display_name"] == "Team Simulator"
    assert summary.json()["tags"][0]["resource_id"] == "service/team-sim/tags/featured"

    assert apis.status_code == 200
    assert apis.json()[0]["resource_id"] == "service/team-sim/apis/hello"
    assert apis.json()[0]["policy_scope"] == {"scope_type": "api", "scope_name": "hello"}
    assert apis.json()[0]["revision"] == "2"
    assert apis.json()[0]["tags"] == ["featured"]

    assert operations.status_code == 200
    assert operations.json()[0]["resource_id"] == "service/team-sim/apis/hello/operations/getHello"
    assert operations.json()[0]["policy_scope"] == {"scope_type": "operation", "scope_name": "hello:getHello"}
    assert operations.json()[0]["tags"] == ["featured"]

    assert products.status_code == 200
    assert products.json()[0]["resource_id"] == "service/team-sim/products/starter"
    assert products.json()[0]["groups"] == ["admins"]
    assert products.json()[0]["tags"] == ["featured"]

    assert subscriptions.status_code == 200
    assert subscriptions.json()[0]["resource_id"] == "service/team-sim/subscriptions/sub-starter-dev"

    assert backends.status_code == 200
    assert backends.json()[0]["resource_id"] == "service/team-sim/backends/hello-backend"

    assert named_values.status_code == 200
    assert named_values.json()[0]["resource_id"] == "service/team-sim/named-values/backend-secret"
    assert named_values.json()[0]["value"] == "***"
    assert named_values.json()[0]["resolved"]["value"] == "***"

    assert loggers.status_code == 200
    assert loggers.json()[0]["resource_id"] == "service/team-sim/loggers/appinsights"
    assert loggers.json()[0]["application_insights"]["instrumentation_key"] == "***"

    assert diagnostics.status_code == 200
    assert diagnostics.json()[0]["resource_id"] == "service/team-sim/diagnostics/applicationinsights"
    assert diagnostics.json()[0]["logger_resource_id"] == "service/team-sim/loggers/appinsights"

    assert version_sets.status_code == 200
    assert version_sets.json()[0]["resource_id"] == "service/team-sim/api-version-sets/public"

    assert fragments.status_code == 200
    assert fragments.json()[0]["resource_id"] == "service/team-sim/policy-fragments/inject-stage"

    assert users.status_code == 200
    assert users.json()[0]["groups"] == ["admins"]
    assert users.json()[0]["resource_id"] == "service/team-sim/users/dev-1"

    assert groups.status_code == 200
    assert groups.json()[0]["users"] == ["dev-1"]
    assert groups.json()[0]["resource_id"] == "service/team-sim/groups/admins"
    assert groups.json()[0]["products"] == ["starter"]

    assert group_users.status_code == 200
    assert group_users.json()[0]["resource_id"] == "service/team-sim/groups/admins/users/dev-1"
    assert group_users.json()[0]["user_resource_id"] == "service/team-sim/users/dev-1"

    assert tags.status_code == 200
    assert tags.json()[0]["resource_id"] == "service/team-sim/tags/featured"

    assert api_tags.status_code == 200
    assert api_tags.json()[0]["resource_id"] == "service/team-sim/apis/hello/tags/featured"

    assert api_revisions.status_code == 200
    assert api_revisions.json()[0]["resource_id"] == "service/team-sim/apis/hello/revisions/1"

    assert api_releases.status_code == 200
    assert api_releases.json()[0]["resource_id"] == "service/team-sim/apis/hello/releases/public"

    assert operation_tags.status_code == 200
    assert operation_tags.json()[0]["resource_id"] == "service/team-sim/apis/hello/operations/getHello/tags/featured"

    assert product_tags.status_code == 200
    assert product_tags.json()[0]["resource_id"] == "service/team-sim/products/starter/tags/featured"

    assert product_groups.status_code == 200
    assert product_groups.json()[0]["resource_id"] == "service/team-sim/products/starter/groups/admins"


def test_management_logger_and_diagnostic_endpoints_are_read_only_and_descriptive() -> None:
    app = create_app(
        config=GatewayConfig(
            service={"name": "team-sim", "display_name": "Team Simulator"},
            allow_anonymous=True,
            control_plane=ControlPlaneConfig(enabled=True),
            loggers={
                "appinsights": LoggerConfig(
                    logger_type="application_insights",
                    description="Primary telemetry sink",
                    resource_id="/subscriptions/test/resourceGroups/rg/providers/Microsoft.Insights/components/demo",
                    application_insights=LoggerApplicationInsightsConfig(
                        instrumentation_key="ikey-secret",
                        connection_string="InstrumentationKey=ikey-secret;IngestionEndpoint=https://example.test/",
                    ),
                )
            },
            diagnostics={
                "applicationinsights": DiagnosticConfig(
                    identifier="applicationinsights",
                    logger_id="appinsights",
                    always_log_errors=True,
                    sampling_percentage=5.0,
                    verbosity="verbose",
                    http_correlation_protocol="W3C",
                    frontend_request=DiagnosticHttpMessageConfig(
                        body_bytes=32,
                        headers_to_log=["content-type", "accept"],
                    ),
                )
            },
        )
    )

    with TestClient(app) as client:
        headers = OPERATOR
        logger_resp = client.get("/apim/management/loggers/appinsights", headers=headers)
        diagnostic_resp = client.get("/apim/management/diagnostics/applicationinsights", headers=headers)

    assert logger_resp.status_code == 200
    assert logger_resp.json()["description"] == "Primary telemetry sink"
    assert logger_resp.json()["application_insights"]["connection_string"] == "***"

    assert diagnostic_resp.status_code == 200
    assert diagnostic_resp.json()["logger_id"] == "appinsights"
    assert diagnostic_resp.json()["logger_resource_id"] == "service/team-sim/loggers/appinsights"
    assert diagnostic_resp.json()["frontend_request"]["body_bytes"] == 32


def test_management_api_schema_endpoints_and_put_preserve_imported_metadata() -> None:
    app = create_app(
        config=GatewayConfig(
            service={"name": "team-sim", "display_name": "Team Simulator"},
            allow_anonymous=True,
            control_plane=ControlPlaneConfig(enabled=True),
            apis={
                "weather": ApiConfig(
                    subscription_required=False,
                    name="weather",
                    path="weather",
                    upstream_base_url=_http_url("weather-upstream"),
                    operations={
                        "current": OperationConfig(
                            name="current",
                            method="GET",
                            url_template="/current/{city}",
                            description="Get current weather",
                            template_parameters=[
                                OperationParameterConfig(
                                    name="city",
                                    required=True,
                                    type="string",
                                    description="City slug",
                                )
                            ],
                            request=OperationRequestMetadataConfig(
                                headers=[
                                    OperationParameterConfig(
                                        name="x-region",
                                        required=False,
                                        type="string",
                                        description="Preferred region",
                                    )
                                ]
                            ),
                            responses=[
                                OperationResponseMetadataConfig(
                                    status_code=200,
                                    description="Weather payload",
                                    representations=[
                                        OperationRepresentationConfig(
                                            content_type="application/json",
                                            schema_id="WeatherResponse",
                                            type_name="WeatherResponse",
                                        )
                                    ],
                                )
                            ],
                        )
                    },
                    schemas={
                        "WeatherResponse": ApiSchemaConfig(
                            content_type="application/json",
                            value='{"type":"object","properties":{"temperature":{"type":"number"}}}',
                        )
                    },
                )
            },
        )
    )

    with TestClient(app) as client:
        headers = OPERATOR

        list_schemas = client.get("/apim/management/apis/weather/schemas", headers=headers)
        get_schema = client.get("/apim/management/apis/weather/schemas/WeatherResponse", headers=headers)
        update_api = client.put(
            "/apim/management/apis/weather",
            headers=headers,
            json={
                "subscription_required": False,
                "name": "weather",
                "path": "weather-v2",
                "upstream_base_url": _http_url("weather-upstream-v2"),
            },
        )
        update_operation = client.put(
            "/apim/management/apis/weather/operations/current",
            headers=headers,
            json={
                "name": "current",
                "method": "GET",
                "url_template": "/current/{city}",
            },
        )
        get_operation = client.get("/apim/management/apis/weather/operations/current", headers=headers)

    assert list_schemas.status_code == 200
    assert list_schemas.json()[0]["resource_id"] == "service/team-sim/apis/weather/schemas/WeatherResponse"

    assert get_schema.status_code == 200
    assert get_schema.json()["content_type"] == "application/json"

    assert update_api.status_code == 200
    assert update_api.json()["path"] == "weather-v2"
    assert update_api.json()["operations"][0]["id"] == "current"
    assert update_api.json()["schemas"][0]["id"] == "WeatherResponse"

    assert update_operation.status_code == 200
    assert update_operation.json()["description"] == "Get current weather"
    assert update_operation.json()["template_parameters"][0]["name"] == "city"
    assert update_operation.json()["request"]["headers"][0]["name"] == "x-region"
    assert update_operation.json()["responses"][0]["representations"][0]["schema_id"] == "WeatherResponse"

    assert get_operation.status_code == 200
    assert get_operation.json()["description"] == "Get current weather"


def test_management_operation_mock_response_flow_uses_authored_response_example() -> None:
    app = create_app(
        config=GatewayConfig(
            allow_anonymous=True,
            control_plane=ControlPlaneConfig(enabled=True),
            apis={
                "test-api": ApiConfig(
                    subscription_required=False,
                    name="test-api",
                    path="test-api",
                    upstream_base_url=_http_url("upstream"),
                )
            },
        ),
        http_client=httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _: (_ for _ in ()).throw(AssertionError("Upstream should not be called"))
            )
        ),
    )

    with TestClient(app) as client:
        headers = OPERATOR
        upsert_operation = client.put(
            "/apim/management/apis/test-api/operations/test-call",
            headers=headers,
            json={
                "name": "Test call",
                "method": "GET",
                "url_template": "/test",
                "responses": [
                    {
                        "status_code": 200,
                        "representations": [
                            {
                                "content_type": "text/plain",
                                "examples": [{"name": "plain", "value": "not-json"}],
                            },
                            {
                                "content_type": "application/json",
                                "examples": [{"name": "ok", "value": {"sampleField": "test"}}],
                            },
                        ],
                    }
                ],
            },
        )
        update_policy = client.put(
            "/apim/management/policies/operation/test-api%3Atest-call",
            headers=headers,
            json={
                "xml": '<policies><inbound><mock-response status-code="200" content-type="application/json" /></inbound><backend /><outbound /><on-error /></policies>'
            },
        )
        mocked = client.get("/test-api/test")

    assert upsert_operation.status_code == 200
    assert upsert_operation.json()["responses"][0]["representations"][0]["examples"][0]["value"] == "not-json"
    assert upsert_operation.json()["responses"][0]["representations"][1]["content_type"] == "application/json"
    assert update_policy.status_code == 200
    assert mocked.status_code == 200
    assert mocked.json() == {"sampleField": "test"}


def test_management_api_revision_and_release_endpoints_and_put_preserve_metadata() -> None:
    app = create_app(
        config=GatewayConfig(
            service={"name": "team-sim", "display_name": "Team Simulator"},
            allow_anonymous=True,
            control_plane=ControlPlaneConfig(enabled=True),
            apis={
                "weather": ApiConfig(
                    subscription_required=False,
                    name="weather",
                    path="weather",
                    upstream_base_url=_http_url("weather-upstream"),
                    revision="2",
                    revision_description="Current revision",
                    source_api_id="service/team-sim/apis/weather;rev=1",
                    is_current=True,
                    is_online=True,
                    revisions={
                        "1": ApiRevisionConfig(
                            revision="1", description="Initial revision", is_current=False, is_online=False
                        ),
                        "2": ApiRevisionConfig(
                            revision="2",
                            description="Current revision",
                            is_current=True,
                            is_online=True,
                            source_api_id="service/team-sim/apis/weather;rev=1",
                        ),
                    },
                    releases={
                        "public": ApiReleaseConfig(
                            name="public",
                            api_id="service/team-sim/apis/weather;rev=2",
                            notes="Shipped publicly",
                            revision="2",
                        )
                    },
                )
            },
        )
    )

    with TestClient(app) as client:
        headers = OPERATOR

        list_revisions = client.get("/apim/management/apis/weather/revisions", headers=headers)
        get_revision = client.get("/apim/management/apis/weather/revisions/2", headers=headers)
        list_releases = client.get("/apim/management/apis/weather/releases", headers=headers)
        get_release = client.get("/apim/management/apis/weather/releases/public", headers=headers)
        update_api = client.put(
            "/apim/management/apis/weather",
            headers=headers,
            json={
                "subscription_required": False,
                "name": "weather",
                "path": "weather-v2",
                "upstream_base_url": _http_url("weather-upstream-v2"),
            },
        )
        get_api = client.get("/apim/management/apis/weather", headers=headers)

    assert list_revisions.status_code == 200
    assert list_revisions.json()[0]["resource_id"] == "service/team-sim/apis/weather/revisions/1"

    assert get_revision.status_code == 200
    assert get_revision.json()["is_current"] is True

    assert list_releases.status_code == 200
    assert list_releases.json()[0]["resource_id"] == "service/team-sim/apis/weather/releases/public"

    assert get_release.status_code == 200
    assert get_release.json()["revision"] == "2"

    assert update_api.status_code == 200
    assert update_api.json()["revision"] == "2"
    assert update_api.json()["revisions"][1]["id"] == "2"
    assert update_api.json()["releases"][0]["id"] == "public"

    assert get_api.status_code == 200
    assert get_api.json()["releases"][0]["notes"] == "Shipped publicly"


@pytest.mark.contract("MGMT-OPENAPI-IMPORT")
def test_management_api_import_openapi_endpoint_creates_routable_api() -> None:
    upstream_urls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        upstream_urls.append(str(req.url))
        return httpx.Response(200, json={"ok": True})

    spec = json.dumps(
        {
            "openapi": "3.0.1",
            "info": {"title": "Petstore", "version": "1.0.0"},
            "servers": [{"url": _http_url("upstream/api")}],
            "paths": {
                "/pets": {
                    "get": {
                        "operationId": "listPets",
                    }
                }
            },
        }
    )

    app = create_app(
        config=GatewayConfig(
            allow_anonymous=True,
            control_plane=ControlPlaneConfig(enabled=True),
            apis={},
        ),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    with TestClient(app) as client:
        headers = OPERATOR
        imported = client.post(
            "/apim/management/apis/petstore/import",
            headers=headers,
            json={
                "subscription_required": False,
                "name": "Petstore",
                "path": "store",
                "content_format": "openapi+json",
                "content_value": spec,
                "upstream_base_url": _http_url("upstream/api"),
            },
        )
        routed = client.get("/store/pets")

    assert imported.status_code == 200
    assert imported.json()["import"]["operation_count"] == 1
    assert imported.json()["api"]["operations"][0]["id"] == "listPets"
    assert routed.status_code == 200
    assert routed.json() == {"ok": True}
    assert upstream_urls == [_http_url("upstream/api/pets")]


def test_management_api_version_set_crud_endpoints_work_for_api_authored_configs() -> None:
    app = create_app(
        config=GatewayConfig(
            allow_anonymous=True,
            control_plane=ControlPlaneConfig(enabled=True),
            apis={},
        )
    )

    with TestClient(app) as client:
        headers = OPERATOR
        created = client.put(
            "/apim/management/api-version-sets/public",
            headers=headers,
            json={
                "display_name": "Public",
                "versioning_scheme": "Header",
                "version_header_name": "x-api-version",
            },
        )
        fetched = client.get("/apim/management/api-version-sets/public", headers=headers)
        deleted = client.delete("/apim/management/api-version-sets/public", headers=headers)

    assert created.status_code == 200
    assert created.json()["versioning_scheme"] == "Header"
    assert fetched.status_code == 200
    assert "default_version" not in fetched.json()
    assert deleted.status_code == 200
    assert deleted.json()["deleted"] is True


def test_management_api_revision_and_release_crud_endpoints_work() -> None:
    app = create_app(
        config=GatewayConfig(
            service={"name": "team-sim", "display_name": "Team Simulator"},
            allow_anonymous=True,
            control_plane=ControlPlaneConfig(enabled=True),
            apis={
                "weather": ApiConfig(
                    subscription_required=False,
                    name="weather",
                    path="weather",
                    upstream_base_url=_http_url("weather-upstream"),
                )
            },
        )
    )

    with TestClient(app) as client:
        headers = OPERATOR
        first_revision = client.put(
            "/apim/management/apis/weather/revisions/1",
            headers=headers,
            json={"description": "Initial revision", "is_current": False, "is_online": False},
        )
        second_revision = client.put(
            "/apim/management/apis/weather/revisions/2",
            headers=headers,
            json={
                "description": "Current revision",
                "is_current": True,
                "is_online": True,
                "source_api_id": "service/team-sim/apis/weather;rev=1",
            },
        )
        release = client.put(
            "/apim/management/apis/weather/releases/public",
            headers=headers,
            json={"notes": "Published", "revision": "2"},
        )
        fetched_api = client.get("/apim/management/apis/weather", headers=headers)
        deleted_release = client.delete("/apim/management/apis/weather/releases/public", headers=headers)
        deleted_revision = client.delete("/apim/management/apis/weather/revisions/1", headers=headers)

    assert first_revision.status_code == 200
    assert second_revision.status_code == 200
    assert second_revision.json()["is_current"] is True
    assert release.status_code == 200
    assert release.json()["api_id"] == "service/team-sim/apis/weather;rev=2"
    assert fetched_api.status_code == 200
    assert fetched_api.json()["revision"] == "2"
    assert fetched_api.json()["revisions"][1]["id"] == "2"
    assert fetched_api.json()["releases"][0]["id"] == "public"
    assert deleted_release.status_code == 200
    assert deleted_revision.status_code == 200
    assert deleted_revision.json()["deleted"] is True


@pytest.mark.contract("MGMT-REVISION-SNAPSHOTS")
def test_api_revisions_route_isolated_snapshots_and_release_promotes_revision() -> None:
    upstream_hosts: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        upstream_hosts.append(req.url.host)
        return httpx.Response(200, json={"upstream": req.url.host})

    app = create_app(
        config=GatewayConfig(
            allow_anonymous=True,
            control_plane=ControlPlaneConfig(enabled=True),
            apis={
                "weather": ApiConfig(
                    subscription_required=False,
                    name="weather",
                    path="weather",
                    upstream_base_url=_http_url("weather-v1"),
                    operations={"get": OperationConfig(name="get", method="GET", url_template="/forecast")},
                )
            },
        ),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    with TestClient(app) as client:
        headers = OPERATOR
        invalid_revision = client.put(
            "/apim/management/apis/weather/revisions/2",
            headers=headers,
            json={"definition": {"path": None}},
        )
        forbidden_path_change = client.put(
            "/apim/management/apis/weather/revisions/2",
            headers=headers,
            json={"definition": {"path": "weather-v2"}},
        )
        forbidden_protocol_change = client.put(
            "/apim/management/apis/weather/revisions/2",
            headers=headers,
            json={"definition": {"protocols": ["https"]}},
        )
        invalid_policy = client.put(
            "/apim/management/apis/weather/revisions/2",
            headers=headers,
            json={"definition": {"policies_xml": "<policies"}},
        )
        invalid_operation_policy = client.put(
            "/apim/management/apis/weather/revisions/2",
            headers=headers,
            json={
                "definition": {
                    "operations": {
                        "get": {
                            "name": "get",
                            "method": "GET",
                            "url_template": "/forecast",
                            "policies_xml": "<policies",
                        }
                    }
                }
            },
        )
        created = client.put(
            "/apim/management/apis/weather/revisions/2",
            headers=headers,
            json={
                "description": "Use the new forecast backend",
                "is_online": True,
                "definition": {"upstream_base_url": _http_url("weather-v2")},
            },
        )
        initial_revision = client.get("/apim/management/apis/weather/revisions", headers=headers)
        current_before_release = client.get("/weather/forecast")
        explicit_revision = client.get("/weather;rev=2/forecast")
        released = client.put(
            "/apim/management/apis/weather/releases/public",
            headers=headers,
            json={"revision": "2", "notes": "Forecast backend updated"},
        )
        current_after_release = client.get("/weather/forecast")
        edited_current = client.put(
            "/apim/management/apis/weather",
            headers=headers,
            json={"subscription_required": False, "path": "weather", "upstream_base_url": _http_url("weather-v3")},
        )
        explicit_edited_current = client.get("/weather;rev=2/forecast")
        offline = client.put(
            "/apim/management/apis/weather/revisions/2",
            headers=headers,
            json={"is_online": False},
        )
        offline_request = client.get("/weather;rev=2/forecast")

    assert initial_revision.status_code == 200
    assert [revision["id"] for revision in initial_revision.json()] == ["1", "2"]
    assert invalid_revision.status_code == 400
    assert forbidden_path_change.status_code == 400
    assert forbidden_protocol_change.status_code == 400
    assert invalid_policy.status_code == 400
    assert invalid_operation_policy.status_code == 400
    assert created.status_code == 200
    assert created.json()["definition"]["upstream_base_url"] == _http_url("weather-v2")
    assert created.json()["is_current"] is False
    assert created.json()["is_online"] is True
    assert current_before_release.json() == {"upstream": "weather-v1"}
    assert explicit_revision.json() == {"upstream": "weather-v2"}
    assert released.status_code == 200
    assert released.json()["notes"] == "Forecast backend updated"
    assert current_after_release.json() == {"upstream": "weather-v2"}
    assert edited_current.status_code == 200
    assert explicit_edited_current.json() == {"upstream": "weather-v3"}
    assert offline.status_code == 200
    assert offline_request.status_code == 404
    assert upstream_hosts == ["weather-v1", "weather-v2", "weather-v2", "weather-v3"]


def _configured_api_app(**api: Any) -> Any:
    hello = ApiConfig(
        name="Hello",
        path="hello",
        upstream_base_url=_http_url("hello-backend"),
        subscription_required=False,
        operations={"get": OperationConfig(name="Get", method="GET", url_template="/")},
        **api,
    )
    return create_app(
        config=GatewayConfig(
            allow_anonymous=True, control_plane=ControlPlaneConfig(enabled=True), apis={"hello": hello}
        ),
        http_client=httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(200, text=request.url.host))
        ),
    )


@pytest.mark.contract("MGMT-REVISION-SNAPSHOTS")
def test_an_api_from_configuration_starts_with_current_revision_one() -> None:
    with TestClient(_configured_api_app()) as client:
        revisions = client.get("/apim/management/apis/hello/revisions", headers=OPERATOR).json()
        assert [(item["id"], item["is_current"], item["is_online"]) for item in revisions] == [("1", True, True)]
        assert client.get("/apim/management/apis/hello", headers=OPERATOR).json()["revision"] == "1"
        assert client.get("/hello;rev=1").status_code == 200
        assert client.get("/hello;rev=2").status_code == 404
        released = client.put(
            "/apim/management/apis/hello/releases/first", headers=OPERATOR, json={"revision": "1", "notes": "First"}
        )
        assert released.status_code == 200
        assert client.get("/hello").status_code == 200


@pytest.mark.contract("MGMT-REVISION-SNAPSHOTS")
def test_a_configured_api_keeps_the_revision_number_and_status_it_names() -> None:
    with TestClient(_configured_api_app(revision="4", is_online=False)) as client:
        revisions = client.get("/apim/management/apis/hello/revisions", headers=OPERATOR).json()
        assert [(item["id"], item["is_online"]) for item in revisions] == [("4", False)]


@pytest.mark.contract("MGMT-REVISION-SNAPSHOTS")
def test_loading_takes_the_current_revision_from_the_api_itself() -> None:
    """A configuration edited by hand can hold a snapshot older than its API."""
    old = {"name": "Hello", "path": "hello", "upstream_base_url": _http_url("old-backend"), "operations": {}}
    app = _configured_api_app(
        revision="1", revisions={"1": ApiRevisionConfig(revision="1", is_current=True, definition=old)}
    )
    with TestClient(app) as client:
        assert client.get("/hello;rev=1").text == client.get("/hello").text == "hello-backend"


@pytest.mark.contract("MGMT-REVISION-SNAPSHOTS")
def test_creating_api_starts_with_current_revision_one() -> None:
    app = create_app(
        config=GatewayConfig(
            allow_anonymous=True,
            control_plane=ControlPlaneConfig(enabled=True),
        ),
        http_client=httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _request: httpx.Response(200, json={"ok": True}))
        ),
    )

    with TestClient(app) as client:
        headers = OPERATOR
        created = client.put(
            "/apim/management/apis/hello",
            headers=headers,
            json={
                "subscription_required": False,
                "name": "Hello",
                "path": "hello",
                "upstream_base_url": _http_url("hello-backend"),
            },
        )
        operation = client.put(
            "/apim/management/apis/hello/operations/get-hello",
            headers=headers,
            json={"name": "Get hello", "method": "GET", "url_template": "/"},
        )
        revisions = client.get("/apim/management/apis/hello/revisions", headers=headers)
        explicit_initial_revision = client.get("/hello;rev=1")

    assert created.status_code == 200
    assert operation.status_code == 200
    assert created.json()["revision"] == "1"
    assert revisions.status_code == 200
    assert len(revisions.json()) == 1
    assert revisions.json()[0]["id"] == "1"
    assert revisions.json()[0]["is_current"] is True
    assert revisions.json()[0]["is_online"] is True
    assert explicit_initial_revision.status_code == 200


@pytest.mark.contract("MGMT-REVISION-SNAPSHOTS")
def test_explicit_revision_selects_versioned_api_and_does_not_fall_through_snapshots() -> None:
    def versioned_api(api_id: str, version: str, *, item_upstream: str, include_missing: bool) -> ApiConfig:
        operations = {
            "item": OperationConfig(name="item", method="GET", url_template="/items"),
        }
        if include_missing:
            operations["missing"] = OperationConfig(name="missing", method="GET", url_template="/missing")
        api = ApiConfig(
            subscription_required=False,
            name=api_id,
            path="shared",
            upstream_base_url=_http_url(item_upstream),
            api_version_set="shared-versions",
            api_version=version,
            revision="1",
            is_current=True,
            is_online=True,
            operations=operations,
        )
        initial_definition = api.model_dump(mode="python", exclude={"revisions", "releases"})
        revision_definition = dict(initial_definition)
        revision_definition["upstream_base_url"] = _http_url(f"{item_upstream}-revision")
        if version == "v2":
            revision_definition["operations"] = {"item": initial_definition["operations"]["item"]}
        api.revisions = {
            "1": ApiRevisionConfig(revision="1", is_current=True, is_online=True, definition=initial_definition),
            "2": ApiRevisionConfig(revision="2", is_current=False, is_online=True, definition=revision_definition),
        }
        return api

    app = create_app(
        config=GatewayConfig(
            allow_anonymous=True,
            api_version_sets={
                "shared-versions": ApiVersionSetConfig(
                    display_name="Shared API versions",
                    versioning_scheme=ApiVersioningScheme.Header,
                    version_header_name="X-Api-Version",
                )
            },
            apis={
                "v1": versioned_api("v1", "v1", item_upstream="shared-v1", include_missing=True),
                "v2": versioned_api("v2", "v2", item_upstream="shared-v2", include_missing=True),
            },
        ),
        http_client=httpx.AsyncClient(
            transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"upstream": req.url.host}))
        ),
    )

    with TestClient(app) as client:
        headers = {"X-Api-Version": "v2"}
        revision_item = client.get("/shared;rev=2/items", headers=headers)
        missing_from_revision = client.get("/shared;rev=2/missing", headers=headers)

    assert revision_item.status_code == 200
    assert revision_item.json() == {"upstream": "shared-v2-revision"}
    assert missing_from_revision.status_code == 404


def test_management_tag_crud_and_links_persist_without_parent_put_wiping_assignments(
    tmp_path: Path, monkeypatch
) -> None:
    config_path = tmp_path / "apim-tags.json"
    config_path.write_text(
        json.dumps(
            {
                "service": {"name": "tag-sim", "display_name": "Tag Simulator"},
                "allow_anonymous": True,
                "control_plane": {"enabled": True},
                "products": {"starter": {"name": "Starter", "require_subscription": True}},
                "apis": {
                    "weather": {
                        "subscription_required": False,
                        "name": "weather",
                        "path": "weather",
                        "upstream_base_url": _http_url("weather-upstream"),
                        "operations": {"current": {"name": "current", "method": "GET", "url_template": "/current"}},
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("APIM_CONFIG_PATH", str(config_path))

    app = create_app()
    with TestClient(app) as client:
        headers = OPERATOR

        created_tag = client.put("/apim/management/tags/featured", headers=headers, json={"display_name": "Featured"})
        api_link = client.put("/apim/management/apis/weather/tags/featured", headers=headers)
        product_link = client.put("/apim/management/products/starter/tags/featured", headers=headers)
        operation_link = client.put("/apim/management/apis/weather/operations/current/tags/featured", headers=headers)

        api_update = client.put(
            "/apim/management/apis/weather",
            headers=headers,
            json={
                "subscription_required": False,
                "name": "weather",
                "path": "weather-v2",
                "upstream_base_url": _http_url("weather-upstream-v2"),
            },
        )
        product_update = client.put(
            "/apim/management/products/starter",
            headers=headers,
            json={"name": "Starter", "description": "Starter tier", "require_subscription": True},
        )
        operation_update = client.put(
            "/apim/management/apis/weather/operations/current",
            headers=headers,
            json={"name": "current", "method": "GET", "url_template": "/current"},
        )

        list_tags = client.get("/apim/management/tags", headers=headers)
        api_tags = client.get("/apim/management/apis/weather/tags", headers=headers)
        product_tags = client.get("/apim/management/products/starter/tags", headers=headers)
        operation_tags = client.get("/apim/management/apis/weather/operations/current/tags", headers=headers)

        persisted_after_create = json.loads(config_path.read_text(encoding="utf-8"))

        deleted_tag = client.delete("/apim/management/tags/featured", headers=headers)
        persisted_after_delete = json.loads(config_path.read_text(encoding="utf-8"))

    assert created_tag.status_code == 200
    assert created_tag.json()["resource_id"] == "service/tag-sim/tags/featured"

    assert api_link.status_code == 200
    assert api_link.json()["resource_id"] == "service/tag-sim/apis/weather/tags/featured"

    assert product_link.status_code == 200
    assert product_link.json()["resource_id"] == "service/tag-sim/products/starter/tags/featured"

    assert operation_link.status_code == 200
    assert operation_link.json()["resource_id"] == "service/tag-sim/apis/weather/operations/current/tags/featured"

    assert api_update.status_code == 200
    assert api_update.json()["tags"] == ["featured"]

    assert product_update.status_code == 200
    assert product_update.json()["tags"] == ["featured"]

    assert operation_update.status_code == 200
    assert operation_update.json()["tags"] == ["featured"]

    assert list_tags.status_code == 200
    assert list_tags.json()[0]["display_name"] == "Featured"

    assert api_tags.status_code == 200
    assert api_tags.json()[0]["resource_id"] == "service/tag-sim/apis/weather/tags/featured"

    assert product_tags.status_code == 200
    assert product_tags.json()[0]["resource_id"] == "service/tag-sim/products/starter/tags/featured"

    assert operation_tags.status_code == 200
    assert operation_tags.json()[0]["resource_id"] == "service/tag-sim/apis/weather/operations/current/tags/featured"

    assert persisted_after_create["tags"]["featured"]["display_name"] == "Featured"
    assert persisted_after_create["apis"]["weather"]["tags"] == ["featured"]
    assert persisted_after_create["apis"]["weather"]["operations"]["current"]["tags"] == ["featured"]
    assert persisted_after_create["products"]["starter"]["tags"] == ["featured"]

    assert deleted_tag.status_code == 200
    assert "featured" not in persisted_after_delete["tags"]
    assert persisted_after_delete["apis"]["weather"]["tags"] == []
    assert persisted_after_delete["apis"]["weather"]["operations"]["current"]["tags"] == []
    assert persisted_after_delete["products"]["starter"]["tags"] == []


def test_management_group_crud_and_product_group_links_persist_without_product_put_wiping_assignments(
    tmp_path: Path, monkeypatch
) -> None:
    config_path = tmp_path / "apim-groups.json"
    config_path.write_text(
        json.dumps(
            {
                "service": {"name": "group-sim", "display_name": "Group Simulator"},
                "allow_anonymous": True,
                "control_plane": {"enabled": True},
                "products": {"starter": {"name": "Starter", "require_subscription": True}},
                "groups": {},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("APIM_CONFIG_PATH", str(config_path))

    app = create_app()
    with TestClient(app) as client:
        headers = OPERATOR

        created_group = client.put(
            "/apim/management/groups/developers",
            headers=headers,
            json={"name": "Developers", "description": "Internal developers", "type": "custom"},
        )
        group_link = client.put("/apim/management/products/starter/groups/developers", headers=headers)
        product_update = client.put(
            "/apim/management/products/starter",
            headers=headers,
            json={"name": "Starter", "description": "Starter tier", "require_subscription": True},
        )
        list_groups = client.get("/apim/management/groups", headers=headers)
        get_group = client.get("/apim/management/groups/developers", headers=headers)
        product_groups = client.get("/apim/management/products/starter/groups", headers=headers)

        persisted_after_create = json.loads(config_path.read_text(encoding="utf-8"))

        deleted_group = client.delete("/apim/management/groups/developers", headers=headers)
        persisted_after_delete = json.loads(config_path.read_text(encoding="utf-8"))

    assert created_group.status_code == 200
    assert created_group.json()["resource_id"] == "service/group-sim/groups/developers"
    assert created_group.json()["description"] == "Internal developers"

    assert group_link.status_code == 200
    assert group_link.json()["resource_id"] == "service/group-sim/products/starter/groups/developers"

    assert product_update.status_code == 200
    assert product_update.json()["groups"] == ["developers"]

    assert list_groups.status_code == 200
    assert list_groups.json()[0]["products"] == ["starter"]

    assert get_group.status_code == 200
    assert get_group.json()["type"] == "custom"

    assert product_groups.status_code == 200
    assert product_groups.json()[0]["group_resource_id"] == "service/group-sim/groups/developers"

    assert persisted_after_create["groups"]["developers"]["name"] == "Developers"
    assert persisted_after_create["products"]["starter"]["groups"] == ["developers"]

    assert deleted_group.status_code == 200
    assert "developers" not in persisted_after_delete["groups"]
    assert persisted_after_delete["products"]["starter"]["groups"] == []


def test_management_user_crud_and_group_user_links_persist_without_group_put_wiping_memberships(
    tmp_path: Path, monkeypatch
) -> None:
    config_path = tmp_path / "apim-group-users.json"
    config_path.write_text(
        json.dumps(
            {
                "service": {"name": "user-sim", "display_name": "User Simulator"},
                "allow_anonymous": True,
                "control_plane": {"enabled": True},
                "users": {},
                "groups": {"developers": {"id": "developers", "name": "Developers"}},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("APIM_CONFIG_PATH", str(config_path))

    app = create_app()
    with TestClient(app) as client:
        headers = OPERATOR

        created_user = client.put(
            "/apim/management/users/alice",
            headers=headers,
            json={
                "email": "alice@example.com",
                "first_name": "Alice",
                "last_name": "Dev",
                "note": "Internal developer",
                "state": "active",
                "confirmation": "invite",
            },
        )
        group_user_link = client.put("/apim/management/groups/developers/users/alice", headers=headers)
        group_update = client.put(
            "/apim/management/groups/developers",
            headers=headers,
            json={"name": "Developers", "description": "Engineering team", "type": "custom"},
        )
        list_users = client.get("/apim/management/users", headers=headers)
        group_users = client.get("/apim/management/groups/developers/users", headers=headers)
        get_user = client.get("/apim/management/users/alice", headers=headers)

        persisted_after_create = json.loads(config_path.read_text(encoding="utf-8"))

        deleted_user = client.delete("/apim/management/users/alice", headers=headers)
        persisted_after_delete = json.loads(config_path.read_text(encoding="utf-8"))

    assert created_user.status_code == 200
    assert created_user.json()["resource_id"] == "service/user-sim/users/alice"
    assert created_user.json()["first_name"] == "Alice"
    assert created_user.json()["groups"] == []

    assert group_user_link.status_code == 200
    assert group_user_link.json()["resource_id"] == "service/user-sim/groups/developers/users/alice"

    assert group_update.status_code == 200
    assert group_update.json()["users"] == ["alice"]

    assert list_users.status_code == 200
    assert list_users.json()[0]["groups"] == ["developers"]

    assert group_users.status_code == 200
    assert group_users.json()[0]["user_resource_id"] == "service/user-sim/users/alice"

    assert get_user.status_code == 200
    assert get_user.json()["name"] == "Alice Dev"

    assert persisted_after_create["groups"]["developers"]["users"] == ["alice"]
    assert persisted_after_create["users"]["alice"]["email"] == "alice@example.com"

    assert deleted_user.status_code == 200
    assert "alice" not in persisted_after_delete["users"]
    assert persisted_after_delete["groups"]["developers"]["users"] == []


def test_management_crud_persists_api_authored_resources(tmp_path: Path, monkeypatch) -> None:
    config_path = tmp_path / "apim.json"
    config_path.write_text(
        json.dumps(
            {
                "service": {"name": "persisted-sim", "display_name": "Persisted Simulator"},
                "allow_anonymous": True,
                "control_plane": {"enabled": True},
                "products": {},
                "backends": {},
                "named_values": {},
                "policy_fragments": {},
                "apis": {},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("APIM_CONFIG_PATH", str(config_path))

    app = create_app()
    with TestClient(app) as client:
        headers = OPERATOR

        product = client.put(
            "/apim/management/products/starter",
            headers=headers,
            json={"name": "Starter", "description": "Starter tier", "require_subscription": True},
        )
        backend = client.put(
            "/apim/management/backends/weather-backend",
            headers=headers,
            json={"url": _http_url("weather-backend"), "description": "Weather backend"},
        )
        named_value = client.put(
            "/apim/management/named-values/upstream-key",
            headers=headers,
            json={"value": "abc123", "secret": True},
        )
        fragment = client.put(
            "/apim/management/policy-fragments/add-stage",
            headers=headers,
            json={"xml": '<set-header name="x-stage" exists-action="override"><value>dev</value></set-header>'},
        )
        api = client.put(
            "/apim/management/apis/weather",
            headers=headers,
            json={
                "subscription_required": False,
                "name": "weather",
                "path": "weather",
                "upstream_base_url": _http_url("weather-backend"),
                "backend": "weather-backend",
                "products": ["starter"],
                "policies_xml": "<policies><inbound><base /></inbound><backend><forward-request /></backend><outbound /><on-error /></policies>",
            },
        )
        operation = client.put(
            "/apim/management/apis/weather/operations/current",
            headers=headers,
            json={
                "name": "current",
                "method": "GET",
                "url_template": "/current",
                "products": ["starter"],
            },
        )

        persisted_after_create = json.loads(config_path.read_text(encoding="utf-8"))

        delete_operation = client.delete("/apim/management/apis/weather/operations/current", headers=headers)
        delete_api = client.delete("/apim/management/apis/weather", headers=headers)
        delete_fragment = client.delete("/apim/management/policy-fragments/add-stage", headers=headers)

        persisted_after_delete = json.loads(config_path.read_text(encoding="utf-8"))

    assert product.status_code == 200
    assert product.json()["resource_id"] == "service/persisted-sim/products/starter"

    assert backend.status_code == 200
    assert backend.json()["resource_id"] == "service/persisted-sim/backends/weather-backend"

    assert named_value.status_code == 200
    assert named_value.json()["resource_id"] == "service/persisted-sim/named-values/upstream-key"

    assert fragment.status_code == 200
    assert fragment.json()["resource_id"] == "service/persisted-sim/policy-fragments/add-stage"

    assert api.status_code == 200
    assert api.json()["resource_id"] == "service/persisted-sim/apis/weather"

    assert operation.status_code == 200
    assert operation.json()["resource_id"] == "service/persisted-sim/apis/weather/operations/current"

    assert persisted_after_create["routes"] == []
    assert "starter" in persisted_after_create["products"]
    assert "weather-backend" in persisted_after_create["backends"]
    assert "upstream-key" in persisted_after_create["named_values"]
    assert "add-stage" in persisted_after_create["policy_fragments"]
    assert "weather" in persisted_after_create["apis"]
    assert "current" in persisted_after_create["apis"]["weather"]["operations"]

    assert delete_operation.status_code == 200
    assert delete_api.status_code == 200
    assert delete_fragment.status_code == 200
    assert "current" not in persisted_after_delete["apis"].get("weather", {}).get("operations", {})
    assert "weather" not in persisted_after_delete["apis"]
    assert "add-stage" not in persisted_after_delete["policy_fragments"]


def test_management_delete_product_uses_management_plane_and_removes_subscriptions() -> None:
    app = create_app(
        config=GatewayConfig(
            allow_anonymous=True,
            control_plane=ControlPlaneConfig(enabled=True),
            products={"starter": ProductConfig(name="Starter", require_subscription=True)},
            subscription=SubscriptionConfig(
                subscriptions={
                    "demo": Subscription(
                        id="demo",
                        name="Demo",
                        keys=SubscriptionKeyPair(primary="good", secondary="good2"),
                        products=["starter"],
                    )
                }
            ),
        )
    )

    with TestClient(app) as client:
        headers = OPERATOR
        deleted = client.delete("/apim/management/products/starter?deleteSubscriptions=true", headers=headers)
        subscription = client.get("/apim/management/subscriptions/demo", headers=headers)

    assert deleted.status_code == 200
    assert deleted.json() == {"deleted": True, "product_id": "starter", "remaining": 0}
    assert subscription.status_code == 404


def test_management_subscription_crud_endpoints_delegate_through_management_plane() -> None:
    app = create_app(
        config=GatewayConfig(
            allow_anonymous=True,
            control_plane=ControlPlaneConfig(enabled=True),
            products={"starter": ProductConfig(name="Starter", require_subscription=True)},
        )
    )

    with TestClient(app) as client:
        headers = OPERATOR
        created = client.post(
            "/apim/management/subscriptions",
            headers=headers,
            json={"id": "demo", "name": "Demo", "products": ["starter"]},
        )
        updated = client.patch(
            "/apim/management/subscriptions/demo",
            headers=headers,
            json={"name": "Demo Plus", "state": "suspended", "products": ["starter"]},
        )
        deleted = client.delete("/apim/management/subscriptions/demo", headers=headers)

    assert created.status_code == 200
    assert created.json()["name"] == "Demo"
    assert created.json()["products"] == ["starter"]
    assert created.json()["state"] == "active"

    assert updated.status_code == 200
    assert updated.json()["name"] == "Demo Plus"
    assert updated.json()["state"] == "suspended"
    assert updated.json()["products"] == ["starter"]

    assert deleted.status_code == 200
    assert deleted.json() == {"deleted": True, "subscription_id": "demo", "remaining": 0}


def test_management_subscription_payload_exposes_api_scope() -> None:
    """Management subscription payloads expose the configured APIM scope.

    https://learn.microsoft.com/en-us/azure/api-management/api-management-subscriptions
    """
    app = create_app(
        config=GatewayConfig(
            allow_anonymous=True,
            control_plane=ControlPlaneConfig(enabled=True),
            apis={"weather": ApiConfig(name="Weather", path="weather", upstream_base_url="")},
        )
    )

    with TestClient(app) as client:
        response = client.post(
            "/apim/management/subscriptions",
            headers=OPERATOR,
            json={"id": "api-sub", "name": "API", "scope": "api", "api_id": "weather"},
        )

    assert response.status_code == 200
    assert response.json()["scope"] == "api"
    assert response.json()["api_id"] == "weather"
    assert response.json()["products"] == []


def test_platform_style_mounted_config_allows_jwt_requests(tmp_path: Path, monkeypatch) -> None:
    issuer = _http_url("issuer.example")
    audience = "api-app"
    jwks, private_key = _make_rsa_jwks()
    token = _make_token(
        private_key=private_key,
        issuer=issuer,
        audience=audience,
        extra_claims={"realm_access": {"roles": ["user"]}},
    )

    config_path = tmp_path / "platform-mounted.json"
    config_path.write_text(
        json.dumps(
            {
                "allow_anonymous": False,
                "oidc": {"issuer": issuer, "audience": audience, "jwks": jwks},
                "control_plane": {"enabled": True},
                "products": {
                    "subnet-calculator": {
                        "name": "Subnet Calculator",
                        "require_subscription": True,
                    }
                },
                "subscription": {
                    "required": True,
                    "subscriptions": {
                        "platform-demo": {
                            "id": "platform-demo",
                            "name": "platform-demo",
                            "keys": {"primary": "platform-demo-key", "secondary": "platform-demo-key-secondary"},
                            "products": ["subnet-calculator"],
                        }
                    },
                },
                "routes": [
                    {
                        "name": "subnet-calculator-api",
                        "path_prefix": "/api",
                        "upstream_base_url": _http_url("upstream"),
                        "upstream_path_prefix": "/api",
                        "product": "subnet-calculator",
                        "authz": {"required_roles": ["user"]},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("APIM_CONFIG_PATH", str(config_path))

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url == httpx.URL(_http_url("upstream/api/health"))
        return httpx.Response(200, json={"ok": True})

    app = create_app(http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    with TestClient(app) as client:
        health = client.get("/apim/health")
        startup = client.get("/apim/startup")
        status = client.get("/apim/management/status", headers=OPERATOR)
        ok = client.get(
            "/api/health",
            headers={
                "Authorization": f"Bearer {token}",
                "Ocp-Apim-Subscription-Key": "platform-demo-key",
            },
        )

    assert health.status_code == 200
    assert startup.status_code == 200
    assert status.status_code == 200
    assert status.json()["service"]["name"] == "apim-simulator"
    assert ok.status_code == 200


def test_management_policy_get_put_updates_route_policy_in_memory() -> None:
    policy_xml = """\
<policies>
  <inbound />
  <backend><forward-request /></backend>
  <outbound />
  <on-error />
</policies>
"""

    config = GatewayConfig(
        allow_anonymous=True,
        control_plane=ControlPlaneConfig(enabled=True),
        routes=[
            RouteConfig(
                name="r1",
                path_prefix="/api",
                upstream_base_url=_http_url("upstream"),
                upstream_path_prefix="/api",
                policies_xml=policy_xml,
            )
        ],
    )

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.headers.get("x-managed") == "1"
        return httpx.Response(200, json={"ok": True})

    app = create_app(config=config, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    with TestClient(app) as client:
        current = client.get("/apim/management/policies/route/r1", headers=OPERATOR)
        assert current.status_code == 200
        assert current.json()["xml"] == as_azure_returns(policy_xml)

        updated = client.put(
            "/apim/management/policies/route/r1",
            headers=OPERATOR,
            json={
                "xml": """\
<policies>
  <inbound>
    <set-header name="x-managed" exists-action="override"><value>1</value></set-header>
  </inbound>
  <backend><forward-request /></backend>
  <outbound />
  <on-error />
</policies>
"""
            },
        )
        assert updated.status_code == 200

        ok = client.get("/api/health")

    assert ok.status_code == 200


def test_management_replay_returns_response_and_trace() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url == httpx.URL(_http_url("upstream/api/health?mode=debug"))
        return httpx.Response(200, json={"ok": True})

    app = create_app(
        config=GatewayConfig(
            allow_anonymous=True,
            control_plane=ControlPlaneConfig(enabled=True),
            trace_enabled=True,
            trace_allow_unauthenticated=True,
            proxy_streaming=False,
            routes=[
                RouteConfig(
                    name="r1",
                    path_prefix="/api",
                    upstream_base_url=_http_url("upstream"),
                    upstream_path_prefix="/api",
                )
            ],
        ),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    with TestClient(app) as client:
        replay = client.post(
            "/apim/management/replay",
            headers=OPERATOR,
            json={"method": "GET", "path": "/api/health", "query": {"mode": "debug"}},
        )

    assert replay.status_code == 200
    payload = replay.json()
    assert payload["response"]["status_code"] == 200
    assert payload["trace_id"]
    assert payload["trace"]["route"] == "r1"


def test_management_replay_traces_without_the_public_trace_header() -> None:
    received: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        received.append(req)
        return httpx.Response(200, json={"ok": True})

    app = create_app(
        config=GatewayConfig(
            allow_anonymous=True,
            control_plane=ControlPlaneConfig(enabled=True),
            trace_enabled=True,
            proxy_streaming=False,
            routes=[RouteConfig(name="r1", path_prefix="/api", upstream_base_url=_http_url("upstream"))],
        ),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    with TestClient(app) as client:
        replay = client.post("/apim/management/replay", headers=OPERATOR, json={"method": "GET", "path": "/api/health"})
        public = client.get("/api/health", headers={"x-apim-trace": "true"})

    payload = replay.json()
    assert payload["trace_id"] and payload["trace"]["route"] == "r1"
    assert payload["response"]["headers"]["apim-trace-id"] == payload["trace_id"]
    assert "apim-debug-authorization" not in received[0].headers
    assert not app.state.debug_credentials
    assert "x-apim-trace-id" not in public.headers


def test_management_replay_rejects_invalid_base64() -> None:
    app = create_app(config=GatewayConfig(control_plane=ControlPlaneConfig(enabled=True)))

    with TestClient(app) as client:
        replay = client.post(
            "/apim/management/replay",
            headers=OPERATOR,
            json={"method": "POST", "path": "/api/health", "body_base64": "!!!!"},
        )

    assert replay.status_code == 400
    assert replay.json()["detail"] == "Invalid base64 replay body"


def test_management_replay_uses_https_replay_base_url(monkeypatch: pytest.MonkeyPatch) -> None:
    created_base_urls: list[str | None] = []
    real_async_client = httpx.AsyncClient

    class RecordingAsyncClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            created_base_urls.append(kwargs.get("base_url"))
            self._client = real_async_client(*args, **kwargs)

        async def __aenter__(self) -> httpx.AsyncClient:
            await self._client.__aenter__()
            return self._client

        async def __aexit__(self, exc_type: object, exc: object, tb: object) -> bool | None:
            return await self._client.__aexit__(exc_type, exc, tb)

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url == httpx.URL("https://upstream/api/health?mode=debug")
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr("app.main.httpx.AsyncClient", RecordingAsyncClient)

    app = create_app(
        config=GatewayConfig(
            allow_anonymous=True,
            control_plane=ControlPlaneConfig(enabled=True),
            trace_enabled=True,
            trace_allow_unauthenticated=True,
            proxy_streaming=False,
            routes=[
                RouteConfig(
                    name="r1",
                    path_prefix="/api",
                    upstream_base_url="https://upstream",
                    upstream_path_prefix="/api",
                )
            ],
        ),
        http_client=real_async_client(transport=httpx.MockTransport(handler)),
    )

    with TestClient(app) as client:
        replay = client.post(
            "/apim/management/replay",
            headers=OPERATOR,
            json={"method": "GET", "path": "/api/health", "query": {"mode": "debug"}},
        )

    assert replay.status_code == 200
    assert created_base_urls == ["https://apim-replay.local"]


def test_mtls_mode_disabled_allows_requests_without_cert() -> None:
    """When client_certificate mode is disabled, requests without certs succeed."""
    app = create_app(
        config=GatewayConfig(
            allow_anonymous=True,
            client_certificate=ClientCertificateConfig(mode=ClientCertificateMode.Disabled),
            routes=[
                RouteConfig(
                    name="default",
                    path_prefix="/api",
                    upstream_base_url=_http_url("upstream"),
                )
            ],
        ),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"ok": True}))),
    )
    with TestClient(app) as client:
        resp = client.get("/api/test")
        assert resp.status_code == 200


def test_mtls_mode_required_rejects_request_without_cert() -> None:
    """Gateway authentication errors use the APIM envelope.

    https://learn.microsoft.com/en-us/azure/api-management/api-management-error-handling-policies
    """
    app = create_app(
        config=GatewayConfig(
            allow_anonymous=True,
            client_certificate=ClientCertificateConfig(mode=ClientCertificateMode.Required),
            routes=[
                RouteConfig(
                    name="default",
                    path_prefix="/api",
                    upstream_base_url=_http_url("upstream"),
                )
            ],
        ),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"ok": True}))),
    )
    with TestClient(app) as client:
        resp = client.get("/api/test")
        assert resp.status_code == 401
        assert resp.json() == {"statusCode": 401, "message": "Client certificate required"}


def test_mtls_mode_required_accepts_request_with_cert() -> None:
    """When client_certificate mode is required, requests with cert headers succeed."""
    app = create_app(
        config=GatewayConfig(
            allow_anonymous=True,
            client_certificate=ClientCertificateConfig(
                allow_simulated_headers=True, mode=ClientCertificateMode.Required
            ),
            routes=[
                RouteConfig(
                    name="default",
                    path_prefix="/api",
                    upstream_base_url=_http_url("upstream"),
                )
            ],
        ),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"ok": True}))),
    )
    with TestClient(app) as client:
        resp = client.get(
            "/api/test",
            headers={
                "X-Client-Cert-Subject": "CN=client,O=test",
                "X-Client-Cert-Issuer": "CN=ca,O=test",
            },
        )
        assert resp.status_code == 200


def test_mtls_mode_optional_allows_requests_without_cert() -> None:
    """When client_certificate mode is optional, requests without certs succeed."""
    app = create_app(
        config=GatewayConfig(
            allow_anonymous=True,
            client_certificate=ClientCertificateConfig(mode=ClientCertificateMode.Optional),
            routes=[
                RouteConfig(
                    name="default",
                    path_prefix="/api",
                    upstream_base_url=_http_url("upstream"),
                )
            ],
        ),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"ok": True}))),
    )
    with TestClient(app) as client:
        resp = client.get("/api/test")
        assert resp.status_code == 200


def test_mtls_trusted_cert_by_thumbprint() -> None:
    """When trusted_certificates is configured, thumbprints match case-insensitively.

    https://learn.microsoft.com/en-us/azure/api-management/validate-client-certificate-policy
    """
    app = create_app(
        config=GatewayConfig(
            allow_anonymous=True,
            client_certificate=ClientCertificateConfig(
                allow_simulated_headers=True,
                mode=ClientCertificateMode.Required,
                trusted_certificates=[
                    TrustedClientCertificateConfig(
                        name="allowed-client",
                        thumbprint="ABC123DEF456",
                    )
                ],
            ),
            routes=[
                RouteConfig(
                    name="default",
                    path_prefix="/api",
                    upstream_base_url=_http_url("upstream"),
                )
            ],
        ),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"ok": True}))),
    )
    with TestClient(app) as client:
        # Matching thumbprint (case-insensitive)
        resp = client.get(
            "/api/test",
            headers={"X-Client-Cert-Thumbprint": "abc123def456"},
        )
        assert resp.status_code == 200

        # Non-matching thumbprint
        resp = client.get(
            "/api/test",
            headers={"X-Client-Cert-Thumbprint": "wrong-thumbprint"},
        )
        assert resp.status_code == 403
        assert resp.json() == {"statusCode": 403, "message": "Client certificate not trusted"}


def test_mtls_trusted_cert_by_subject() -> None:
    """A trusted identity requires an exact subject claim match.

    https://learn.microsoft.com/en-us/azure/api-management/validate-client-certificate-policy
    """
    app = create_app(
        config=GatewayConfig(
            allow_anonymous=True,
            client_certificate=ClientCertificateConfig(
                allow_simulated_headers=True,
                mode=ClientCertificateMode.Required,
                trusted_certificates=[
                    TrustedClientCertificateConfig(
                        name="allowed-client",
                        subject="CN=allowed-client",
                    )
                ],
            ),
            routes=[
                RouteConfig(
                    name="default",
                    path_prefix="/api",
                    upstream_base_url=_http_url("upstream"),
                )
            ],
        ),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"ok": True}))),
    )
    with TestClient(app) as client:
        # Matching subject (exact)
        resp = client.get(
            "/api/test",
            headers={"X-Client-Cert-Subject": "CN=allowed-client"},
        )
        assert resp.status_code == 200

        # Substring matches are not accepted.
        resp = client.get(
            "/api/test",
            headers={"X-Client-Cert-Subject": "CN=allowed-client,O=test"},
        )
        assert resp.status_code == 403


def test_mtls_trusted_identity_requires_all_configured_claims() -> None:
    """All claims on one identity must match; identities are the OR boundary.

    https://learn.microsoft.com/en-us/azure/api-management/validate-client-certificate-policy
    """
    app = create_app(
        config=GatewayConfig(
            allow_anonymous=True,
            client_certificate=ClientCertificateConfig(
                allow_simulated_headers=True,
                mode=ClientCertificateMode.Required,
                trusted_certificates=[
                    TrustedClientCertificateConfig(
                        name="allowed-client",
                        subject="CN=allowed-client",
                        issuer="CN=internal-ca",
                    ),
                    TrustedClientCertificateConfig(name="fallback", thumbprint="FALLBACK"),
                ],
            ),
            routes=[
                RouteConfig(
                    name="default",
                    path_prefix="/api",
                    upstream_base_url=_http_url("upstream"),
                )
            ],
        ),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"ok": True}))),
    )
    with TestClient(app) as client:
        matching = client.get(
            "/api/test",
            headers={
                "X-Client-Cert-Subject": "CN=allowed-client",
                "X-Client-Cert-Issuer": "CN=internal-ca",
            },
        )
        missing_issuer = client.get(
            "/api/test",
            headers={"X-Client-Cert-Subject": "CN=allowed-client"},
        )
        fallback = client.get("/api/test", headers={"X-Client-Cert-Thumbprint": "fallback"})

    assert matching.status_code == 200
    assert missing_issuer.status_code == 403
    assert fallback.status_code == 200


def test_mtls_trusted_cert_by_issuer() -> None:
    """When trusted_certificates is configured, issuer matches are exact.

    https://learn.microsoft.com/en-us/azure/api-management/validate-client-certificate-policy
    """
    app = create_app(
        config=GatewayConfig(
            allow_anonymous=True,
            client_certificate=ClientCertificateConfig(
                allow_simulated_headers=True,
                mode=ClientCertificateMode.Required,
                trusted_certificates=[
                    TrustedClientCertificateConfig(
                        name="allowed-issuer",
                        issuer="CN=internal-ca",
                    )
                ],
            ),
            routes=[
                RouteConfig(
                    name="default",
                    path_prefix="/api",
                    upstream_base_url=_http_url("upstream"),
                )
            ],
        ),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"ok": True}))),
    )
    with TestClient(app) as client:
        # Matching issuer
        resp = client.get(
            "/api/test",
            headers={"X-Client-Cert-Issuer": "CN=internal-ca"},
        )
        assert resp.status_code == 200

        # Substring matches are not accepted.
        resp = client.get(
            "/api/test",
            headers={"X-Client-Cert-Issuer": "CN=internal-ca,O=myorg"},
        )
        assert resp.status_code == 403


def test_mtls_custom_header_names() -> None:
    """Custom header names for client cert info are respected."""
    app = create_app(
        config=GatewayConfig(
            allow_anonymous=True,
            client_certificate=ClientCertificateConfig(
                allow_simulated_headers=True,
                mode=ClientCertificateMode.Required,
                subject_header="X-SSL-Client-Subject",
                issuer_header="X-SSL-Client-Issuer",
                thumbprint_header="X-SSL-Client-Fingerprint",
            ),
            routes=[
                RouteConfig(
                    name="default",
                    path_prefix="/api",
                    upstream_base_url=_http_url("upstream"),
                )
            ],
        ),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"ok": True}))),
    )
    with TestClient(app) as client:
        # Standard headers - should fail (no cert detected)
        resp = client.get(
            "/api/test",
            headers={"X-Client-Cert-Subject": "CN=client"},
        )
        assert resp.status_code == 401

        # Custom headers - should succeed
        resp = client.get(
            "/api/test",
            headers={"X-SSL-Client-Subject": "CN=client"},
        )
        assert resp.status_code == 200


@pytest.mark.contract("GW-STARTUP-PROBE")
def test_startup_probe_returns_200_when_ready() -> None:
    """Startup probe returns 200 once app is ready."""
    app = create_app(
        config=GatewayConfig(
            allow_anonymous=True,
            routes=[
                RouteConfig(
                    name="default",
                    path_prefix="/api",
                    upstream_base_url=_http_url("upstream"),
                )
            ],
        ),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"ok": True}))),
    )
    with TestClient(app) as client:
        resp = client.get("/apim/startup")
        assert resp.status_code == 200
        assert resp.json()["status"] == "started"


@pytest.mark.contract("MGMT-RELOAD")
def test_reload_endpoint_reloads_config() -> None:
    """Reload endpoint triggers config reload."""
    app = create_app(
        config=GatewayConfig(
            allow_anonymous=True,
            control_plane=ControlPlaneConfig(enabled=True),
            routes=[
                RouteConfig(
                    name="default",
                    path_prefix="/api",
                    upstream_base_url=_http_url("upstream"),
                )
            ],
        ),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"ok": True}))),
    )
    with TestClient(app) as client:
        resp = client.post("/apim/reload", headers=OPERATOR)
        assert resp.status_code == 200
        assert resp.json()["status"] == "reloaded"
        assert "routes" in resp.json()


def test_reload_requires_a_token() -> None:
    app = create_app(
        config=GatewayConfig(
            allow_anonymous=True,
            control_plane=ControlPlaneConfig(enabled=True),
            routes=[
                RouteConfig(
                    name="default",
                    path_prefix="/api",
                    upstream_base_url=_http_url("upstream"),
                )
            ],
        ),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"ok": True}))),
    )
    with TestClient(app) as client:
        # Without token - should fail
        resp = client.post("/apim/reload")
        assert resp.status_code == 401

        # With correct token - should succeed
        resp = client.post("/apim/reload", headers=OPERATOR)
        assert resp.status_code == 200
        assert resp.json()["status"] == "reloaded"


def test_named_values_resolve_in_backend_credentials_and_are_masked_in_trace() -> None:
    config = GatewayConfig(
        allow_anonymous=True,
        trace_enabled=True,
        trace_allow_unauthenticated=True,
        proxy_streaming=False,
        named_values={
            "backend-host": NamedValueConfig(value="backend.example.test"),
            "backend-secret": NamedValueConfig(value="super-secret-token", secret=True),
        },
        backends={
            "b1": BackendConfig(
                url="https://{{backend-host}}",
                authorization_scheme="Bearer",
                authorization_parameter="{{backend-secret}}",
                header_credentials={"x-backend-name": "{{backend-host}}"},
                query_credentials={"sig": "{{backend-secret}}"},
            )
        },
        routes=[
            RouteConfig(
                name="r1",
                path_prefix="/api",
                upstream_base_url=_http_url("ignored"),
                upstream_path_prefix="/api",
                backend="b1",
            )
        ],
    )

    def handler(req: httpx.Request) -> httpx.Response:
        assert str(req.url) == "https://backend.example.test/api/health?sig=super-secret-token"
        assert req.headers["authorization"] == "Bearer super-secret-token"
        assert req.headers["x-backend-name"] == "backend.example.test"
        return httpx.Response(200, json={"ok": True})

    app = create_app(config=config, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    with TestClient(app) as client:
        resp = client.get("/api/health", headers={"x-apim-trace": "true"})
        trace = client.get(f"/apim/trace/{resp.headers['x-apim-trace-id']}")

    assert resp.status_code == 200
    assert trace.status_code == 200
    payload = trace.json()
    assert payload["selected_backend"]["backend_id"] == "b1"
    assert "super-secret-token" not in json.dumps(payload)


def test_backend_managed_identity_and_client_certificate_headers_are_applied() -> None:
    seen: list[tuple[str, dict[str, str]]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append((str(req.url), dict(req.headers)))
        return httpx.Response(200, json={"ok": True})

    app = create_app(
        config=GatewayConfig(
            allow_anonymous=True,
            workload_identity={"mode": "demo"},
            backends={
                "managed-identity": BackendConfig(
                    url=_http_url("managed-identity-upstream"),
                    auth_type="managed_identity",
                    managed_identity_resource="https://resource.example",
                ),
                "client-certificate": BackendConfig(
                    url=_http_url("client-certificate-upstream"),
                    auth_type="client_certificate",
                    allow_simulated_certificate=True,
                    client_certificate_thumbprints=["thumb-a", "thumb-b"],
                ),
            },
            routes=[
                RouteConfig(
                    name="managed-identity",
                    path_prefix="/mi",
                    upstream_base_url=_http_url("ignored"),
                    upstream_path_prefix="/api",
                    backend="managed-identity",
                ),
                RouteConfig(
                    name="client-certificate",
                    path_prefix="/cc",
                    upstream_base_url=_http_url("ignored"),
                    upstream_path_prefix="/api",
                    backend="client-certificate",
                ),
            ],
        ),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    with TestClient(app) as client:
        mi = client.get("/mi/health")
        cc = client.get("/cc/health")

    assert mi.status_code == 200
    assert cc.status_code == 200
    assert seen[0][0] == _http_url("managed-identity-upstream/api/health")
    assert seen[0][1]["authorization"].startswith("Bearer local-apim-mi.")
    assert "x-apim-managed-identity" not in seen[0][1]
    assert "x-apim-managed-identity-resource" not in seen[0][1]
    assert seen[1][0] == _http_url("client-certificate-upstream/api/health")
    assert seen[1][1]["x-apim-client-certificate"] == "present"
    assert seen[1][1]["x-apim-client-certificate-thumbprints"] == "thumb-a,thumb-b"


def test_validate_jwt_policy_uses_openid_config_and_updates_claim_headers() -> None:
    issuer = "https://issuer.example"
    audience = "sample-api"
    jwks, private_key = _make_rsa_jwks()
    token = _make_token(private_key=private_key, issuer=issuer, audience=audience, extra_claims={"scope": "read"})

    policy = """\
<policies>
  <inbound>
    <validate-jwt header-name="Authorization" require-scheme="Bearer" require-expiration-time="false" output-token-variable-name="jwt">
      <openid-config url="https://issuer.example/.well-known/openid-configuration" />
      <audiences>
        <audience>sample-api</audience>
      </audiences>
      <required-claims>
        <claim name="scope" match="any" separator=" ">
          <value>read</value>
        </claim>
      </required-claims>
    </validate-jwt>
  </inbound>
  <backend><forward-request /></backend>
  <outbound />
  <on-error />
</policies>
"""

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url == httpx.URL("https://issuer.example/.well-known/openid-configuration"):
            return httpx.Response(200, json={"issuer": issuer, "jwks_uri": "https://issuer.example/jwks"})
        if req.url == httpx.URL("https://issuer.example/jwks"):
            return httpx.Response(200, json=jwks)
        assert req.url == httpx.URL(_http_url("upstream/api/health"))
        assert req.headers["x-apim-user-object-id"] == "user-123"
        assert req.headers["x-ms-client-principal-name"] == "demo@dev.test"
        return httpx.Response(200, json={"ok": True})

    app = create_app(
        config=GatewayConfig(
            allow_anonymous=True,
            trace_enabled=True,
            trace_allow_unauthenticated=True,
            proxy_streaming=False,
            inject_simulator_identity_headers=True,
            routes=[
                RouteConfig(
                    name="r1",
                    path_prefix="/api",
                    upstream_base_url=_http_url("upstream"),
                    upstream_path_prefix="/api",
                    policies_xml=policy,
                )
            ],
        ),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    with TestClient(app) as client:
        resp = client.get("/api/health", headers={"Authorization": f"Bearer {token}", "x-apim-trace": "true"})
        trace = client.get(f"/apim/trace/{resp.headers['x-apim-trace-id']}")

    assert resp.status_code == 200
    assert trace.status_code == 200
    payload = trace.json()
    assert payload["jwt_validations"][0]["status"] == "valid"


def test_send_request_policy_can_branch_on_response_body() -> None:
    policy = """\
<policies>
  <inbound>
    <set-variable name="token" value="@(context.Request.Headers.GetValueOrDefault(&quot;Authorization&quot;,&quot;scheme param&quot;).Split(&#x27; &#x27;).Last())" />
    <send-request mode="new" response-variable-name="tokenstate" timeout="20" ignore-error="true">
      <set-url>https://introspection.example/token</set-url>
      <set-method>POST</set-method>
      <set-header name="Authorization" exists-action="override">
        <value>basic demo</value>
      </set-header>
      <set-header name="Content-Type" exists-action="override">
        <value>application/x-www-form-urlencoded</value>
      </set-header>
      <set-body>@($&quot;token={(string)context.Variables[&quot;token&quot;]}&quot;)</set-body>
    </send-request>
    <choose>
      <when condition="@((bool)((IResponse)context.Variables[&quot;tokenstate&quot;]).Body.As&lt;JObject&gt;()[&quot;active&quot;] == false)">
        <return-response>
          <set-status code="401" reason="Unauthorized" />
          <set-header name="WWW-Authenticate" exists-action="override">
            <value>Bearer error=&quot;invalid_token&quot;</value>
          </set-header>
        </return-response>
      </when>
    </choose>
  </inbound>
  <backend><forward-request /></backend>
  <outbound />
  <on-error />
</policies>
"""

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url == httpx.URL("https://introspection.example/token"):
            assert req.method == "POST"
            assert req.content == b"token=opaque"
            return httpx.Response(200, json={"active": False})
        return httpx.Response(200, json={"ok": True})

    app = create_app(
        config=GatewayConfig(
            allow_anonymous=True,
            routes=[
                RouteConfig(
                    name="r1",
                    path_prefix="/api",
                    upstream_base_url=_http_url("upstream"),
                    upstream_path_prefix="/api",
                    policies_xml=policy,
                )
            ],
        ),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    with TestClient(app) as client:
        resp = client.get("/api/health", headers={"Authorization": "Bearer opaque"})

    assert resp.status_code == 401
    assert resp.headers["www-authenticate"] == 'Bearer error="invalid_token"'


def test_set_backend_service_policy_switches_backend_by_query() -> None:
    policy = """\
<policies>
  <inbound>
    <choose>
      <when condition="@(context.Request.Url.Query.GetValueOrDefault(&quot;version&quot;) == &quot;2013-05&quot;)">
        <set-backend-service base-url="http://upstream-v1/api/8.2" />
      </when>
    </choose>
  </inbound>
  <backend><forward-request /></backend>
  <outbound />
  <on-error />
</policies>
"""

    seen_urls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen_urls.append(str(req.url))
        return httpx.Response(200, json={"ok": True})

    app = create_app(
        config=GatewayConfig(
            allow_anonymous=True,
            routes=[
                RouteConfig(
                    name="r1",
                    path_prefix="/api",
                    upstream_base_url=_http_url("upstream-default/api/10.4"),
                    policies_xml=policy,
                )
            ],
        ),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    with TestClient(app) as client:
        resp = client.get("/api/partners/15", params={"version": "2013-05"})

    assert resp.status_code == 200
    assert seen_urls == [_http_url("upstream-v1/api/8.2/partners/15?version=2013-05")]


def test_rate_limit_by_key_supports_response_condition_and_custom_headers() -> None:
    policy = """\
<policies>
  <inbound>
    <rate-limit-by-key
      calls="1"
      renewal-period="60"
      counter-key="@(context.Request.Headers.GetValueOrDefault(&quot;x-key&quot;,&quot;anon&quot;))"
      increment-condition="@(context.Response.StatusCode == 200)"
      retry-after-header-name="X-Retry"
      retry-after-variable-name="retry_after"
      remaining-calls-header-name="X-Remaining"
      remaining-calls-variable-name="remaining_calls"
      total-calls-header-name="X-Total" />
  </inbound>
  <backend><forward-request /></backend>
  <outbound />
  <on-error />
</policies>
"""

    seen_urls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen_urls.append(str(req.url))
        return httpx.Response(200, json={"ok": True})

    app = create_app(
        config=GatewayConfig(
            allow_anonymous=True,
            trace_enabled=True,
            trace_allow_unauthenticated=True,
            proxy_streaming=False,
            routes=[
                RouteConfig(name="r1", path_prefix="/api", upstream_base_url=_http_url("upstream"), policies_xml=policy)
            ],
        ),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    with TestClient(app) as client:
        first = client.get("/api/items", headers={"x-key": "demo", "x-apim-trace": "true"})
        first_trace = client.get(f"/apim/trace/{first.headers['x-apim-trace-id']}")
        # Counted after the response, so a live gateway let one call more than `calls` in (2026-12-11).
        extra = client.get("/api/items", headers={"x-key": "demo"})
        second = client.get("/api/items", headers={"x-key": "demo", "x-apim-trace": "true"})
        second_trace = client.get(f"/apim/trace/{second.headers['x-apim-trace-id']}")

    assert first.status_code == 200
    # What remained before the call, as a live gateway reported it.
    assert first.headers["x-remaining"] == "1"
    assert first.headers["x-total"] == "1"
    assert (extra.status_code, extra.headers["x-remaining"]) == (200, "0")
    assert second.status_code == 429
    assert second.headers["x-retry"]
    assert seen_urls == [_http_url("upstream/items")] * 2
    assert first_trace.json()["policy_variable_writes"][-1]["name"] == "remaining_calls"
    blocked_writes = {write["name"]: write["value"] for write in second_trace.json()["policy_variable_writes"]}
    assert blocked_writes["retry_after"]
    assert blocked_writes["remaining_calls"] == 0


def test_rate_limit_by_key_supports_context_subscription_id_expression() -> None:
    policy = """\
<policies>
  <inbound>
    <rate-limit-by-key calls="1" renewal-period="60" counter-key="@(context.Subscription.Id)" />
    <base />
  </inbound>
  <backend><forward-request /></backend>
  <outbound>
    <set-header name="Custom" exists-action="override">
      <value>My custom value</value>
    </set-header>
    <base />
  </outbound>
  <on-error />
</policies>
"""

    seen_urls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen_urls.append(str(req.url))
        return httpx.Response(200, json={"status": "ok", "path": "/api/health"})

    app = create_app(
        config=GatewayConfig(
            allow_anonymous=True,
            products={"tutorial-product": ProductConfig(name="Tutorial Product", require_subscription=True)},
            subscription=SubscriptionConfig(
                required=False,
                subscriptions={
                    "tutorial-sub": Subscription(
                        id="tutorial-sub",
                        name="tutorial-sub",
                        keys=SubscriptionKeyPair(primary="tutorial-key", secondary="tutorial-key-secondary"),
                        products=["tutorial-product"],
                    )
                },
            ),
            apis={
                "tutorial-api": ApiConfig(
                    subscription_required=False,
                    name="Tutorial API",
                    path="tutorial-api",
                    upstream_base_url=_http_url("mock-backend:8080/api"),
                    products=["tutorial-product"],
                    policies_xml=policy,
                    operations={
                        "health": OperationConfig(name="health", method="GET", url_template="/health"),
                    },
                )
            },
        ),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    with TestClient(app) as client:
        first = client.get("/tutorial-api/health", headers={"Ocp-Apim-Subscription-Key": "tutorial-key"})
        second = client.get("/tutorial-api/health", headers={"Ocp-Apim-Subscription-Key": "tutorial-key"})

    assert first.status_code == 200
    assert first.headers["custom"] == "My custom value"
    assert first.json() == {"status": "ok", "path": "/api/health"}
    assert second.status_code == 429
    assert seen_urls == [_http_url("mock-backend:8080/api/health")]


def test_quota_by_key_respects_first_period_start(monkeypatch: Any) -> None:
    import app.policy as policy_module

    fixed_now = datetime(2026, 4, 2, 10, 1, 0, tzinfo=UTC).timestamp()
    monkeypatch.setattr(policy_module.time, "time", lambda: fixed_now)

    policy = """\
<policies>
  <inbound>
    <quota-by-key
      calls="1"
      renewal-period="300"
      counter-key="@(context.Request.IpAddress)"
      first-period-start="2026-04-02T10:00:00Z" />
  </inbound>
  <backend><forward-request /></backend>
  <outbound />
  <on-error />
</policies>
"""

    seen_urls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen_urls.append(str(req.url))
        return httpx.Response(200, json={"ok": True})

    app = create_app(
        config=GatewayConfig(
            allow_anonymous=True,
            routes=[
                RouteConfig(name="r1", path_prefix="/api", upstream_base_url=_http_url("upstream"), policies_xml=policy)
            ],
        ),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    with TestClient(app) as client:
        first = client.get("/api/health", headers={"X-Forwarded-For": "10.1.2.3"})
        second = client.get("/api/health", headers={"X-Forwarded-For": "10.1.2.3"})

    assert first.status_code == 200
    assert second.status_code == 403
    assert second.headers["retry-after"] == "240"
    assert seen_urls == [_http_url("upstream/health")]


def test_cache_lookup_and_store_hit_and_vary_by_query_parameter() -> None:
    """Response caching varies by the configured query parameter.

    https://learn.microsoft.com/en-us/azure/api-management/cache-lookup-policy
    https://learn.microsoft.com/en-us/azure/api-management/cache-store-policy
    """
    policy = """\
<policies>
  <inbound>
    <cache-lookup
      vary-by-developer="false"
      vary-by-developer-groups="false"
      caching-type="prefer-external"
      downstream-caching-type="public"
      must-revalidate="true">
      <vary-by-query-parameter>version</vary-by-query-parameter>
    </cache-lookup>
  </inbound>
  <backend><forward-request /></backend>
  <outbound>
    <cache-store duration="60" />
  </outbound>
  <on-error />
</policies>
"""

    call_count = {"value": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        call_count["value"] += 1
        return httpx.Response(200, json={"call": call_count["value"]})

    app = create_app(
        config=GatewayConfig(
            allow_anonymous=True,
            proxy_streaming=True,
            routes=[
                RouteConfig(name="r1", path_prefix="/api", upstream_base_url=_http_url("upstream"), policies_xml=policy)
            ],
        ),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    with TestClient(app) as client:
        first = client.get("/api/catalog", params={"version": "v1"})
        second = client.get("/api/catalog", params={"version": "v1"})
        third = client.get("/api/catalog", params={"version": "v2"})

    assert first.json() == {"call": 1}
    assert second.json() == {"call": 1}
    assert third.json() == {"call": 2}
    assert call_count["value"] == 2
    # A live gateway counted max-age down from the duration (2026-12-11).
    assert re.fullmatch(r"public, must-revalidate, max-age=(59|60)", second.headers["cache-control"])


def test_cache_lookup_varies_by_developer_subscription() -> None:
    """Response caching varies by the developer who owns each subscription.

    https://learn.microsoft.com/en-us/azure/api-management/cache-lookup-policy
    """
    policy = """\
<policies>
  <inbound>
    <cache-lookup
      vary-by-developer="true"
      vary-by-developer-groups="false"
      caching-type="internal"
      downstream-caching-type="private"
      must-revalidate="true" />
  </inbound>
  <backend><forward-request /></backend>
  <outbound>
    <cache-store duration="60" />
  </outbound>
  <on-error />
</policies>
"""

    call_count = {"value": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        call_count["value"] += 1
        return httpx.Response(200, json={"call": call_count["value"]})

    app = create_app(
        config=GatewayConfig(
            allow_anonymous=True,
            subscription=SubscriptionConfig(
                required=True,
                subscriptions={
                    "a": Subscription(
                        id="sub-a",
                        name="A",
                        keys=SubscriptionKeyPair(primary="key-a", secondary="key-a-2"),
                        created_by="developer-a",
                    ),
                    "b": Subscription(
                        id="sub-b",
                        name="B",
                        keys=SubscriptionKeyPair(primary="key-b", secondary="key-b-2"),
                        created_by="developer-b",
                    ),
                },
            ),
            routes=[
                RouteConfig(name="r1", path_prefix="/api", upstream_base_url=_http_url("upstream"), policies_xml=policy)
            ],
        ),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    with TestClient(app) as client:
        first = client.get("/api/catalog", headers={"Ocp-Apim-Subscription-Key": "key-a"})
        second = client.get("/api/catalog", headers={"Ocp-Apim-Subscription-Key": "key-a"})
        third = client.get("/api/catalog", headers={"Ocp-Apim-Subscription-Key": "key-b"})

    assert first.json() == {"call": 1}
    assert second.json() == {"call": 1}
    assert third.json() == {"call": 2}
    assert call_count["value"] == 2
    # A live gateway counted max-age down from the duration (2026-12-11).
    assert re.fullmatch(r"must-revalidate, max-age=(59|60), private", second.headers["cache-control"])


def test_cache_lookup_same_developer_shares_subscriptions() -> None:
    """vary-by-developer keys by the subscription owner's developer account.

    https://learn.microsoft.com/en-us/azure/api-management/cache-lookup-policy
    """
    policy = """\
<policies>
  <inbound>
    <cache-lookup vary-by-developer="true" vary-by-developer-groups="false" caching-type="internal" />
  </inbound>
  <backend><forward-request /></backend>
  <outbound><cache-store duration="60" /></outbound>
  <on-error />
</policies>
"""
    call_count = {"value": 0}

    def handler(_: httpx.Request) -> httpx.Response:
        call_count["value"] += 1
        return httpx.Response(200, json={"call": call_count["value"]})

    app = create_app(
        config=GatewayConfig(
            allow_anonymous=True,
            subscription=SubscriptionConfig(
                required=True,
                subscriptions={
                    "a": Subscription(
                        id="sub-a",
                        name="A",
                        keys=SubscriptionKeyPair(primary="key-a", secondary="key-a-2"),
                        created_by="same-developer",
                    ),
                    "b": Subscription(
                        id="sub-b",
                        name="B",
                        keys=SubscriptionKeyPair(primary="key-b", secondary="key-b-2"),
                        created_by="same-developer",
                    ),
                },
            ),
            routes=[
                RouteConfig(name="r1", path_prefix="/api", upstream_base_url=_http_url("upstream"), policies_xml=policy)
            ],
        ),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    with TestClient(app) as client:
        first = client.get("/api/catalog", headers={"Ocp-Apim-Subscription-Key": "key-a"})
        second = client.get("/api/catalog", headers={"Ocp-Apim-Subscription-Key": "key-b"})

    assert first.json() == {"call": 1}
    assert second.json() == {"call": 1}
    assert call_count["value"] == 1


def test_cache_lookup_varies_by_groups_of_subscription_owner() -> None:
    """vary-by-developer-groups uses groups belonging to the subscription owner.

    https://learn.microsoft.com/en-us/azure/api-management/cache-lookup-policy
    """
    policy = """\
<policies>
  <inbound>
    <cache-lookup vary-by-developer="false" vary-by-developer-groups="true" caching-type="internal" />
  </inbound>
  <backend><forward-request /></backend>
  <outbound><cache-store duration="60" /></outbound>
  <on-error />
</policies>
"""
    call_count = {"value": 0}

    def handler(_: httpx.Request) -> httpx.Response:
        call_count["value"] += 1
        return httpx.Response(200, json={"call": call_count["value"]})

    app = create_app(
        config=GatewayConfig(
            allow_anonymous=True,
            groups={"team": GroupConfig(id="team", name="Team", users=["owner-a"])},
            subscription=SubscriptionConfig(
                required=True,
                subscriptions={
                    "a": Subscription(
                        id="sub-a",
                        name="A",
                        keys=SubscriptionKeyPair(primary="key-a", secondary="key-a-2"),
                        created_by="owner-a",
                    ),
                    "b": Subscription(
                        id="sub-b",
                        name="B",
                        keys=SubscriptionKeyPair(primary="key-b", secondary="key-b-2"),
                        created_by="owner-b",
                    ),
                },
            ),
            routes=[
                RouteConfig(name="r1", path_prefix="/api", upstream_base_url=_http_url("upstream"), policies_xml=policy)
            ],
        ),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    with TestClient(app) as client:
        first = client.get("/api/catalog", headers={"Ocp-Apim-Subscription-Key": "key-a"})
        second = client.get("/api/catalog", headers={"Ocp-Apim-Subscription-Key": "key-b"})

    assert first.json() == {"call": 1}
    assert second.json() == {"call": 2}
    assert call_count["value"] == 2


def test_cache_lookup_uses_headers_and_query_after_inbound_mutations() -> None:
    """Cache variation reads the request state after earlier policies run.

    https://learn.microsoft.com/en-us/azure/api-management/cache-lookup-policy
    https://learn.microsoft.com/en-us/azure/api-management/set-header-policy
    https://learn.microsoft.com/en-us/azure/api-management/set-query-parameter-policy
    """
    policy = """\
<policies>
  <inbound>
    <set-header name="x-cache-vary" exists-action="override"><value>@(context.Request.Headers.GetValueOrDefault("x-input", ""))</value></set-header>
    <set-query-parameter name="cache-vary" exists-action="override"><value>@(context.Request.Url.Query.GetValueOrDefault("input", ""))</value></set-query-parameter>
    <cache-lookup vary-by-developer="false" vary-by-developer-groups="false" caching-type="internal">
      <vary-by-header>x-cache-vary</vary-by-header>
      <vary-by-query-parameter>cache-vary</vary-by-query-parameter>
    </cache-lookup>
  </inbound>
  <backend><forward-request /></backend>
  <outbound><cache-store duration="60" /></outbound>
  <on-error />
</policies>
"""
    call_count = {"value": 0}

    def handler(_: httpx.Request) -> httpx.Response:
        call_count["value"] += 1
        return httpx.Response(200, json={"call": call_count["value"]})

    app = create_app(
        config=GatewayConfig(
            allow_anonymous=True,
            routes=[
                RouteConfig(name="r1", path_prefix="/api", upstream_base_url=_http_url("upstream"), policies_xml=policy)
            ],
        ),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    with TestClient(app) as client:
        first = client.get("/api/catalog?input=one", headers={"x-input": "one"})
        same = client.get("/api/catalog?input=one", headers={"x-input": "one"})
        different = client.get("/api/catalog?input=two", headers={"x-input": "two"})

    assert first.json() == {"call": 1}
    assert same.json() == {"call": 1}
    assert different.json() == {"call": 2}
    assert call_count["value"] == 2


def test_cache_lookup_authorization_added_by_policy_disables_private_cache() -> None:
    """Authorization prevents caching unless private response caching is allowed.

    https://learn.microsoft.com/en-us/azure/api-management/cache-lookup-policy
    """
    policy = """\
<policies>
  <inbound>
    <set-header name="authorization" exists-action="override"><value>Bearer injected</value></set-header>
    <cache-lookup vary-by-developer="false" vary-by-developer-groups="false" caching-type="internal" />
  </inbound>
  <backend><forward-request /></backend>
  <outbound><cache-store duration="60" /></outbound>
  <on-error />
</policies>
"""
    call_count = {"value": 0}

    def handler(_: httpx.Request) -> httpx.Response:
        call_count["value"] += 1
        return httpx.Response(200, json={"call": call_count["value"]})

    app = create_app(
        config=GatewayConfig(
            allow_anonymous=True,
            routes=[
                RouteConfig(name="r1", path_prefix="/api", upstream_base_url=_http_url("upstream"), policies_xml=policy)
            ],
        ),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    with TestClient(app) as client:
        first = client.get("/api/catalog")
        second = client.get("/api/catalog")

    assert first.json() == {"call": 1}
    assert second.json() == {"call": 2}
    assert call_count["value"] == 2


@pytest.mark.parametrize("cache_response", [None, "true"])
def test_cache_store_status_default_and_cache_response_override(cache_response: str | None) -> None:
    """cache-store caches only 200 by default, or any response when enabled.

    https://learn.microsoft.com/en-us/azure/api-management/cache-store-policy
    """
    cache_attribute = "" if cache_response is None else f' cache-response="{cache_response}"'
    policy = f"""\
<policies>
  <inbound>
    <cache-lookup vary-by-developer="false" vary-by-developer-groups="false" caching-type="internal" />
  </inbound>
  <backend><forward-request /></backend>
  <outbound><cache-store duration="60"{cache_attribute} /></outbound>
  <on-error />
</policies>
"""
    call_count = {"value": 0}

    def handler(_: httpx.Request) -> httpx.Response:
        call_count["value"] += 1
        return httpx.Response(201, json={"call": call_count["value"]})

    app = create_app(
        config=GatewayConfig(
            allow_anonymous=True,
            routes=[
                RouteConfig(name="r1", path_prefix="/api", upstream_base_url=_http_url("upstream"), policies_xml=policy)
            ],
        ),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    with TestClient(app) as client:
        first = client.get("/api/catalog")
        second = client.get("/api/catalog")

    assert first.json() == {"call": 1}
    assert second.json() == {"call": 1 if cache_response else 2}
    assert call_count["value"] == (1 if cache_response else 2)


def test_cache_lookup_get_with_body_is_still_method_eligible() -> None:
    """APIM documents GET-only lookup but is silent about a GET request body.

    The simulator follows the documented method check and does not add an
    undocumented body-based exclusion.
    https://learn.microsoft.com/en-us/azure/api-management/cache-lookup-policy
    """
    policy = """\
<policies>
  <inbound>
    <cache-lookup vary-by-developer="false" vary-by-developer-groups="false" caching-type="internal" />
  </inbound>
  <backend><forward-request /></backend>
  <outbound><cache-store duration="60" /></outbound>
  <on-error />
</policies>
"""
    call_count = {"value": 0}

    def handler(_: httpx.Request) -> httpx.Response:
        call_count["value"] += 1
        return httpx.Response(200, json={"call": call_count["value"]})

    app = create_app(
        config=GatewayConfig(
            allow_anonymous=True,
            routes=[
                RouteConfig(name="r1", path_prefix="/api", upstream_base_url=_http_url("upstream"), policies_xml=policy)
            ],
        ),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    with TestClient(app) as client:
        first = client.request("GET", "/api/catalog", content=b"request-body")
        second = client.request("GET", "/api/catalog", content=b"request-body")

    assert first.json() == {"call": 1}
    assert second.json() == {"call": 1}
    assert call_count["value"] == 1


def test_gateway_response_cache_hit_with_trace_headers() -> None:
    call_count = {"value": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        call_count["value"] += 1
        return httpx.Response(200, json={"call": call_count["value"]})

    app = create_app(
        config=GatewayConfig(
            allow_anonymous=True,
            cache_enabled=True,
            proxy_streaming=False,
            routes=[RouteConfig(name="r1", path_prefix="/api", upstream_base_url=_http_url("upstream"))],
        ),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    with TestClient(app) as client:
        first = client.get("/api/catalog", params={"version": "v1"}, headers={"x-apim-trace": "true"})
        second = client.get("/api/catalog", params={"version": "v1"}, headers={"x-apim-trace": "true"})

    assert first.status_code == 200
    assert second.status_code == 200
    assert first.headers["x-apim-cache"] == "miss"
    assert second.headers["x-apim-cache"] == "hit"
    assert first.json() == {"call": 1}
    assert second.json() == {"call": 1}
    assert call_count["value"] == 1


@pytest.mark.parametrize("case", ["missing", "expired", "invalid"])
def test_cached_gateway_response_returns_none_for_missing_expired_and_invalid_entries(case: str) -> None:
    _, request = _make_cached_request()
    now = datetime.now(UTC).timestamp()
    if case == "missing":
        cached = None
    elif case == "expired":
        cached = (now - 60, 200, {}, None, b"cached")
    else:
        cached = (now + 60, 700, {}, None, b"cached")

    result = _cached_gateway_response(
        cached=cached,
        request=request,
        route_name="r1",
        policy_req=PolicyRequest(method="GET", path="/api/catalog", query={}, headers={}, variables={}),
        policy_runtime=PolicyRuntime(gateway_config=GatewayConfig()),
        trace_base={"route_name": "r1"},
        trace_collector=None,
        cfg=GatewayConfig(),
        gateway_metrics=SimpleNamespace(cache_events=SimpleNamespace(add=lambda *args, **kwargs: None)),
        correlation_id="corr-123",
        trace_id="trace-123",
    )

    assert result is None


def test_cached_gateway_response_populates_trace_headers_and_trace_store() -> None:
    trace_store_app, request = _make_cached_request()
    cached = (
        datetime.now(UTC).timestamp() + 60,
        200,
        {"content-type": "application/json"},
        "application/json",
        b'{"cached":true}',
    )

    response = _cached_gateway_response(
        cached=cached,
        request=request,
        route_name="r1",
        policy_req=PolicyRequest(method="GET", path="/api/catalog", query={}, headers={}, variables={}),
        policy_runtime=PolicyRuntime(gateway_config=GatewayConfig(trace_enabled=True)),
        trace_base={"route_name": "r1"},
        trace_collector=None,
        cfg=GatewayConfig(trace_enabled=True, trace_allow_unauthenticated=True, emit_simulator_response_headers=True),
        gateway_metrics=SimpleNamespace(cache_events=SimpleNamespace(add=lambda *args, **kwargs: None)),
        correlation_id="corr-123",
        trace_id="trace-123",
    )

    assert response is not None
    assert response.status_code == 200
    assert response.body == b'{"cached":true}'
    assert response.headers["x-apim-cache"] == "hit"
    assert response.headers["x-correlation-id"] == "corr-123"
    assert response.headers["x-apim-trace-id"] == "trace-123"
    assert "x-apim-trace" in response.headers
    assert request.state.apim_cache_result == "hit"
    assert request.state.apim_result_reason == "cache_hit"
    assert request.state.apim_upstream_attempts == 0
    assert trace_store_app.state.trace_store["trace-123"]["trace_id"] == "trace-123"


def test_gateway_rejects_invalid_upstream_status_code() -> None:
    """Gateway-generated backend errors use the APIM JSON envelope.

    https://learn.microsoft.com/en-us/azure/api-management/api-management-error-handling-policies
    """

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(700, json={"error": "invalid"})

    app = create_app(
        config=GatewayConfig(
            allow_anonymous=True,
            routes=[RouteConfig(name="r1", path_prefix="/api", upstream_base_url=_http_url("upstream"))],
        ),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    with TestClient(app) as client:
        resp = client.get("/api/catalog")

    assert resp.status_code == 502
    assert resp.json() == {"statusCode": 502, "message": "Backend API returned invalid status code"}


def test_cache_lookup_value_store_and_remove_value() -> None:
    policy = """\
<policies>
  <inbound>
    <choose>
      <when condition='@(context.Request.Headers.GetValueOrDefault("x-mode", "") == "drop")'>
        <cache-remove-value key="@(context.Request.Headers.GetValueOrDefault(&quot;x-user&quot;,&quot;&quot;))" />
        <return-response>
          <set-status code="200" reason="ok" />
          <set-body>removed</set-body>
        </return-response>
      </when>
    </choose>
    <cache-lookup-value key="@(context.Request.Headers.GetValueOrDefault(&quot;x-user&quot;,&quot;&quot;))" variable-name="session" />
    <choose>
      <when condition="@(context.Variables.GetValueOrDefault(&quot;session&quot;,&quot;&quot;) == &quot;warm&quot;)">
        <return-response>
          <set-status code="200" reason="ok" />
          <set-header name="content-type" exists-action="override"><value>application/json</value></set-header>
          <set-body>{"cached":true}</set-body>
        </return-response>
      </when>
    </choose>
  </inbound>
  <backend><forward-request /></backend>
  <outbound>
    <cache-store-value key="@(context.Request.Headers.GetValueOrDefault(&quot;x-user&quot;,&quot;&quot;))" value="warm" duration="60" />
  </outbound>
  <on-error />
</policies>
"""

    call_count = {"value": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        call_count["value"] += 1
        return httpx.Response(200, json={"call": call_count["value"]})

    app = create_app(
        config=GatewayConfig(
            allow_anonymous=True,
            routes=[
                RouteConfig(name="r1", path_prefix="/api", upstream_base_url=_http_url("upstream"), policies_xml=policy)
            ],
        ),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    with TestClient(app) as client:
        first = client.get("/api/value", headers={"x-user": "alice"})
        second = client.get("/api/value", headers={"x-user": "alice"})
        removed = client.get("/api/value", headers={"x-user": "alice", "x-mode": "drop"})
        third = client.get("/api/value", headers={"x-user": "alice"})

    assert first.json() == {"call": 1}
    assert second.json() == {"cached": True}
    assert removed.text == "removed"
    assert third.json() == {"call": 2}
    assert call_count["value"] == 2


def test_external_cache_policy_is_unsupported_at_runtime() -> None:
    """Policy evaluation failures on gateway routes use the APIM JSON envelope.

    https://learn.microsoft.com/en-us/azure/api-management/api-management-error-handling-policies
    """
    policy = """\
<policies>
  <inbound>
    <cache-lookup-value key="demo" variable-name="value" caching-type="external" />
  </inbound>
  <backend><forward-request /></backend>
  <outbound />
  <on-error />
</policies>
"""

    app = create_app(
        config=GatewayConfig(
            allow_anonymous=True,
            routes=[
                RouteConfig(name="r1", path_prefix="/api", upstream_base_url=_http_url("upstream"), policies_xml=policy)
            ],
        ),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"ok": True}))),
    )

    with TestClient(app) as client:
        resp = client.get("/api/value")

    assert resp.status_code == 500
    assert resp.json() == {"statusCode": 500, "message": "Unsupported caching-type external"}


def test_require_manager_returns_the_service_when_it_exists() -> None:
    service = object()
    assert app_main._require_manager(service) is service


def test_require_manager_reports_a_missing_service_as_a_server_error() -> None:
    """A management plane that never came up is a 500, not a 404."""
    with pytest.raises(HTTPException, match="Management service not initialized") as exc_info:
        app_main._require_manager(None)

    assert exc_info.value.status_code == 500


def test_config_fingerprint_reports_no_change_for_an_unchanged_file(tmp_path: Path) -> None:
    config_path = tmp_path / "apim.json"
    config_path.write_text("{}", encoding="utf-8")

    first = app_main._ConfigFingerprint.read(config_path)
    assert first is not None
    assert not first.succeeds(first)


def test_config_fingerprint_is_none_for_a_missing_file(tmp_path: Path) -> None:
    assert app_main._ConfigFingerprint.read(tmp_path / "absent.json") is None


def test_config_fingerprint_notices_a_swapped_symlink_target() -> None:
    """A ConfigMap update swaps the symlink, and mtime alone can miss it."""
    previous = app_main._ConfigFingerprint(mtime=1.0, target="/data/..2026_01_01")
    current = app_main._ConfigFingerprint(mtime=1.0, target="/data/..2026_01_02")

    assert current.succeeds(previous)


def test_config_fingerprint_notices_a_changed_mtime() -> None:
    previous = app_main._ConfigFingerprint(mtime=1.0, target="")
    current = app_main._ConfigFingerprint(mtime=2.0, target="")

    assert current.succeeds(previous)


def test_config_fingerprint_ignores_an_empty_target() -> None:
    """Empty means 'not a symlink', not 'the symlink went away'."""
    previous = app_main._ConfigFingerprint(mtime=1.0, target="/data/..2026_01_01")
    current = app_main._ConfigFingerprint(mtime=1.0, target="")

    assert not current.succeeds(previous)


def test_config_watcher_skips_reload_when_management_service_unavailable(monkeypatch, tmp_path: Path) -> None:
    config_path = tmp_path / "apim.json"
    config_path.write_text("{}", encoding="utf-8")
    warning_seen = threading.Event()
    original_warning = app_main.logger.warning

    def warning(message: str, *args: Any, **kwargs: Any) -> Any:
        if message == "config watcher skipped reload because management service was unavailable":
            warning_seen.set()
        return original_warning(message, *args, **kwargs)

    monkeypatch.setattr(app_main.logger, "warning", warning)

    async def run_watcher() -> None:
        task = asyncio.create_task(
            app_main._watch_config(str(config_path), resolve_manager=lambda: None, interval=0.01)
        )
        try:
            await asyncio.sleep(0)
            config_path.write_text("updated", encoding="utf-8")
            assert await asyncio.to_thread(warning_seen.wait, 1.0)
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    asyncio.run(run_watcher())


def test_config_watcher_reloads_config_when_management_service_is_available(tmp_path: Path) -> None:
    class DummyManagementService:
        def __init__(self) -> None:
            self.reloaded = threading.Event()

        def reload_config(self) -> None:
            self.reloaded.set()

    dummy = DummyManagementService()
    config_path = tmp_path / "apim.json"
    config_path.write_text("{}", encoding="utf-8")

    async def run_watcher() -> None:
        task = asyncio.create_task(
            app_main._watch_config(str(config_path), resolve_manager=lambda: dummy, interval=0.01)
        )
        try:
            await asyncio.sleep(0)
            config_path.write_text("updated", encoding="utf-8")
            assert await asyncio.to_thread(dummy.reloaded.wait, 1.0)
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    asyncio.run(run_watcher())


def test_config_watcher_survives_a_reload_that_raises(tmp_path: Path) -> None:
    """One bad reload must not take the watcher down with it."""

    class ExplodingService:
        def __init__(self) -> None:
            self.calls = threading.Event()

        def reload_config(self) -> None:
            self.calls.set()
            raise RuntimeError("bad config")

    service = ExplodingService()
    config_path = tmp_path / "apim.json"
    config_path.write_text("{}", encoding="utf-8")

    async def run_watcher() -> None:
        task = asyncio.create_task(
            app_main._watch_config(str(config_path), resolve_manager=lambda: service, interval=0.01)
        )
        try:
            await asyncio.sleep(0)
            config_path.write_text("updated", encoding="utf-8")
            assert await asyncio.to_thread(service.calls.wait, 1.0)
            await asyncio.sleep(0.05)
            assert not task.done(), "watcher died on a failing reload"
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    asyncio.run(run_watcher())


def test_watch_settings_are_inactive_without_a_path(monkeypatch) -> None:
    monkeypatch.setenv("APIM_CONFIG_WATCH", "true")
    monkeypatch.setenv("APIM_CONFIG_PATH", "")
    assert not app_main._WatchSettings.from_env().active


def test_watch_settings_are_inactive_when_watching_is_off(monkeypatch) -> None:
    monkeypatch.setenv("APIM_CONFIG_WATCH", "false")
    monkeypatch.setenv("APIM_CONFIG_PATH", "/etc/apim/config.json")
    assert not app_main._WatchSettings.from_env().active


def test_watch_settings_are_active_when_both_are_set(monkeypatch) -> None:
    monkeypatch.setenv("APIM_CONFIG_WATCH", "TRUE")
    monkeypatch.setenv("APIM_CONFIG_PATH", " /etc/apim/config.json ")
    monkeypatch.setenv("APIM_CONFIG_WATCH_INTERVAL", "2.5")
    settings = app_main._WatchSettings.from_env()

    assert settings.active
    assert settings.path == "/etc/apim/config.json"
    assert settings.interval == 2.5


def test_build_oidc_verifiers_prefers_the_plural_provider_map() -> None:
    cfg = GatewayConfig(
        allow_anonymous=True,
        oidc_providers={
            "a": OIDCConfig(issuer=_http_url("issuer-a"), audience="aud-a"),
            "b": OIDCConfig(issuer=_http_url("issuer-b"), audience="aud-b"),
        },
    )
    assert sorted(app_main._build_oidc_verifiers(cfg)) == ["a", "b"]


def test_build_oidc_verifiers_returns_nothing_when_oidc_is_unconfigured() -> None:
    assert app_main._build_oidc_verifiers(GatewayConfig(allow_anonymous=True)) == {}


def test_the_stderr_log_handler_follows_a_replaced_stream() -> None:
    """The handler must resolve sys.stderr at emit time, not at construction.

    `logging.StreamHandler()` binds whichever stream is current when it is built,
    and the gateway builds this handler once and keeps it for the life of the
    process. Bound early, every later log line goes to a stream nobody reads --
    and if that stream is later closed, each one raises
    `ValueError: I/O operation on closed file`.

    Found by a mutation run: mutmut's clean-test check failed inside the
    `mutants/` copy because logging was first configured under pytest's capture.
    """
    import io
    import logging as stdlib_logging
    import sys as stdlib_sys

    from app.telemetry import _CurrentStderrHandler

    handler = _CurrentStderrHandler()
    handler.setFormatter(stdlib_logging.Formatter("%(message)s"))
    record = stdlib_logging.LogRecord(
        name="test",
        level=stdlib_logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="hello",
        args=(),
        exc_info=None,
    )

    original = stdlib_sys.stderr
    first, second = io.StringIO(), io.StringIO()
    try:
        stdlib_sys.stderr = first
        handler.emit(record)
        stdlib_sys.stderr = second
        handler.emit(record)
    finally:
        stdlib_sys.stderr = original

    assert first.getvalue().strip() == "hello"
    assert second.getvalue().strip() == "hello", "handler is still writing to the stream it was built with"


def test_the_stderr_log_handler_survives_a_closed_original_stream() -> None:
    """The exact failure mode: the stream present at construction gets closed."""
    import io
    import logging as stdlib_logging
    import sys as stdlib_sys

    from app.telemetry import _CurrentStderrHandler

    original = stdlib_sys.stderr
    closed, live = io.StringIO(), io.StringIO()
    try:
        stdlib_sys.stderr = closed
        handler = _CurrentStderrHandler()
        handler.setFormatter(stdlib_logging.Formatter("%(message)s"))
        closed.close()
        stdlib_sys.stderr = live
        handler.emit(
            stdlib_logging.LogRecord(
                name="test",
                level=stdlib_logging.INFO,
                pathname=__file__,
                lineno=1,
                msg="after close",
                args=(),
                exc_info=None,
            )
        )
    finally:
        stdlib_sys.stderr = original

    assert live.getvalue().strip() == "after close"


def test_a_backend_cookie_is_not_sent_on_a_later_call() -> None:
    """A live gateway forwarded no Cookie it had not received (2026-12-11); httpx would keep and replay it."""
    seen: list[str | None] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.headers.get("cookie"))
        return httpx.Response(200, headers={"set-cookie": "session=one-callers"}, json={})

    app = create_app(
        config=GatewayConfig(
            allow_anonymous=True,
            routes=[RouteConfig(name="r1", path_prefix="/api", upstream_base_url=_http_url("upstream"))],
        ),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    with TestClient(app) as client:
        client.get("/api/first")
        client.cookies.clear()
        client.get("/api/second")

    assert seen == [None, None]
