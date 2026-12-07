from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from management_auth import OPERATOR

from app.compat_report import build_compat_report
from app.config import (
    ClientCertificateMode,
    GatewayConfig,
    ProductState,
    RouteConfig,
    SubscriptionState,
)
from app.control_plane import ControlPlaneConfig
from app.main import create_app
from app.terraform_import import config_from_tofu_show_json, import_from_tofu_show_json
from app.urls import http_url


def _tf_json(resources: list[dict]) -> dict:
    return {"values": {"root_module": {"resources": resources}}}


@pytest.mark.contract("TF-IMPORT-MVP")
def test_config_from_tofu_show_json_mvp() -> None:
    tf = _tf_json(
        [
            {
                "address": "azurerm_api_management_product.app_a",
                "type": "azurerm_api_management_product",
                "name": "app_a",
                "values": {"product_id": "app-a", "display_name": "App A", "subscription_required": True},
            },
            {
                "address": "azurerm_api_management_api.app_a",
                "type": "azurerm_api_management_api",
                "name": "app_a",
                "values": {"name": "api", "path": "app-a", "service_url": http_url("upstream")},
            },
            {
                "address": "azurerm_api_management_api_operation.health",
                "type": "azurerm_api_management_api_operation",
                "name": "health",
                "values": {"api_name": "api", "operation_id": "health", "method": "GET", "url_template": "/health"},
            },
            {
                "address": "azurerm_api_management_product_api.app_a",
                "type": "azurerm_api_management_product_api",
                "name": "app_a",
                "values": {"product_id": "app-a", "api_name": "api"},
            },
            {
                "address": "azurerm_api_management_subscription.sub",
                "type": "azurerm_api_management_subscription",
                "name": "sub",
                "values": {
                    "subscription_id": "sub1",
                    "display_name": "demo",
                    "primary_key": "good",
                    "secondary_key": "good2",
                    "product_id": "app-a",
                },
            },
            {
                "address": "azurerm_api_management_api_policy.api",
                "type": "azurerm_api_management_api_policy",
                "name": "api",
                "values": {
                    "api_name": "api",
                    "xml_content": "<policies><inbound><base/></inbound><backend/><outbound/><on-error/></policies>",
                },
            },
            {
                "address": "azurerm_api_management_api_operation_policy.op",
                "type": "azurerm_api_management_api_operation_policy",
                "name": "op",
                "values": {
                    "api_name": "api",
                    "operation_id": "health",
                    "xml_content": "<policies><inbound><base/></inbound><backend/><outbound/><on-error/></policies>",
                },
            },
        ]
    )

    cfg = config_from_tofu_show_json(tf)
    assert cfg.apis["api"].path == "app-a"
    assert cfg.apis["api"].upstream_base_url == http_url("upstream")
    assert cfg.apis["api"].products == ["app-a"]
    assert "health" in cfg.apis["api"].operations
    assert cfg.subscription.subscriptions["sub1"].keys.primary == "good"
    assert cfg.subscription.subscriptions["sub1"].products == ["app-a"]


def test_tofu_import_preserves_an_explicit_root_api_path() -> None:
    cfg = config_from_tofu_show_json(
        _tf_json(
            [
                {
                    "type": "azurerm_api_management_api",
                    "name": "root",
                    "values": {"name": "root", "path": "", "service_url": http_url("upstream")},
                },
                {
                    "type": "azurerm_api_management_api_operation",
                    "name": "health",
                    "values": {"api_name": "root", "operation_id": "health", "url_template": "/health"},
                },
            ]
        )
    )

    assert cfg.apis["root"].path == ""
    assert cfg.materialize_routes()[0].path_prefix == "/health"


def test_tofu_import_rejects_policy_referencing_a_missing_named_value() -> None:
    """Terraform/OpenTofu policy import validates named-value references.

    https://learn.microsoft.com/en-us/azure/api-management/api-management-howto-properties
    """
    tf = _tf_json(
        [
            {
                "address": "azurerm_api_management_api.app",
                "type": "azurerm_api_management_api",
                "name": "app",
                "values": {"name": "app", "path": "app", "service_url": http_url("upstream")},
            },
            {
                "address": "azurerm_api_management_api_policy.app",
                "type": "azurerm_api_management_api_policy",
                "name": "app",
                "values": {
                    "api_name": "app",
                    "xml_content": "<policies><inbound><set-body>{{missing}}</set-body></inbound></policies>",
                },
            },
        ]
    )

    with pytest.raises(ValueError, match="unknown named value"):
        config_from_tofu_show_json(tf)


def test_config_from_tofu_show_json_imports_api_and_all_api_subscription_scopes() -> None:
    """Terraform subscription imports preserve API and all-APIs scopes.

    https://learn.microsoft.com/en-us/azure/api-management/api-management-subscriptions
    """
    tf = _tf_json(
        [
            {
                "address": "azurerm_api_management_api.weather",
                "type": "azurerm_api_management_api",
                "name": "weather",
                "values": {"name": "weather", "path": "weather", "service_url": http_url("upstream")},
            },
            {
                "address": "azurerm_api_management_subscription.api",
                "type": "azurerm_api_management_subscription",
                "name": "api",
                "values": {
                    "subscription_id": "api-sub",
                    "display_name": "API",
                    "primary_key": "api-primary",
                    "secondary_key": "api-secondary",
                    "api_id": "/subscriptions/test/apis/weather",
                },
            },
            {
                "address": "azurerm_api_management_subscription.all",
                "type": "azurerm_api_management_subscription",
                "name": "all",
                "values": {
                    "subscription_id": "all-sub",
                    "display_name": "All APIs",
                    "primary_key": "all-primary",
                    "secondary_key": "all-secondary",
                },
            },
        ]
    )
    cfg = config_from_tofu_show_json(tf)
    api_subscription = cfg.subscription.subscriptions["api-sub"]
    all_subscription = cfg.subscription.subscriptions["all-sub"]
    assert api_subscription.api_id == "weather"
    assert api_subscription.scope.value == "api"
    assert all_subscription.all_apis is True
    assert all_subscription.scope.value == "all-apis"


def test_import_maps_product_publish_state_approval_and_subscription_state() -> None:
    tf = _tf_json(
        [
            {
                "address": "azurerm_api_management_product.hidden",
                "type": "azurerm_api_management_product",
                "name": "hidden",
                "values": {
                    "product_id": "hidden",
                    "display_name": "Hidden",
                    "subscription_required": True,
                    "approval_required": True,
                    "published": False,
                },
            },
            {
                "address": "azurerm_api_management_subscription.pending",
                "type": "azurerm_api_management_subscription",
                "name": "pending",
                "values": {
                    "subscription_id": "pending",
                    "display_name": "pending",
                    "primary_key": "pk",
                    "secondary_key": "sk",
                    "state": "submitted",
                },
            },
        ]
    )

    cfg = config_from_tofu_show_json(tf)
    assert cfg.products["hidden"].state == ProductState.NotPublished
    assert cfg.products["hidden"].approval_required is True
    assert cfg.subscription.subscriptions["pending"].state == SubscriptionState.Submitted


def test_import_drops_approval_required_without_subscription_required() -> None:
    tf = _tf_json(
        [
            {
                "address": "azurerm_api_management_product.open",
                "type": "azurerm_api_management_product",
                "name": "open",
                "values": {
                    "product_id": "open",
                    "display_name": "Open",
                    "subscription_required": False,
                    "approval_required": True,
                },
            },
        ]
    )

    result = import_from_tofu_show_json(tf)
    assert result.config.products["open"].approval_required is False
    assert result.config.products["open"].state == ProductState.Published
    adapted = [d for d in result.diagnostics if d.scope == "product:open" and d.feature == "approval_required"]
    assert len(adapted) == 1
    assert adapted[0].status == "adapted"


def test_management_import_applies_routes() -> None:
    tf = _tf_json(
        [
            {
                "address": "azurerm_api_management_product.app_a",
                "type": "azurerm_api_management_product",
                "name": "app_a",
                "values": {"product_id": "app-a", "display_name": "App A", "subscription_required": True},
            },
            {
                "address": "azurerm_api_management_api.app_a",
                "type": "azurerm_api_management_api",
                "name": "app_a",
                "values": {"name": "api", "path": "app-a", "service_url": http_url("upstream")},
            },
            {
                "address": "azurerm_api_management_api_operation.health",
                "type": "azurerm_api_management_api_operation",
                "name": "health",
                "values": {"api_name": "api", "operation_id": "health", "method": "GET", "url_template": "/health"},
            },
            {
                "address": "azurerm_api_management_product_api.app_a",
                "type": "azurerm_api_management_product_api",
                "name": "app_a",
                "values": {"product_id": "app-a", "api_name": "api"},
            },
            {
                "address": "azurerm_api_management_subscription.sub",
                "type": "azurerm_api_management_subscription",
                "name": "sub",
                "values": {
                    "subscription_id": "sub1",
                    "display_name": "demo",
                    "primary_key": "good",
                    "secondary_key": "good2",
                    "product_id": "app-a",
                },
            },
        ]
    )

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url == httpx.URL(http_url("upstream/health"))
        return httpx.Response(200, json={"ok": True})

    app = create_app(
        config=GatewayConfig(
            allow_anonymous=True,
            control_plane=ControlPlaneConfig(enabled=True),
            routes=[RouteConfig(name="bootstrap", path_prefix="/", upstream_base_url=http_url("bootstrap"))],
        ),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    with TestClient(app) as client:
        imported = client.post(
            "/apim/management/import/tofu-show",
            headers=OPERATOR,
            json=tf,
        )
        assert imported.status_code == 200
        assert imported.json()["routes"] >= 1

        ok = client.get("/app-a/health", headers={"Ocp-Apim-Subscription-Key": "good"})
        assert ok.status_code == 200


def test_import_from_tofu_show_json_supports_openapi_version_sets_and_backend_credentials() -> None:
    fixture = Path(__file__).parent / "fixtures" / "tofu_show" / "sample.json"
    payload = json.loads(fixture.read_text(encoding="utf-8"))

    result = import_from_tofu_show_json(payload)
    cfg = result.config

    assert cfg.api_version_sets["sample-version-set"].version_header_name == "x-api-version"
    assert cfg.apis["sample-api"].api_version_set == "sample-version-set"
    assert cfg.apis["sample-api"].subscription_header_names == ["X-Sample-Key"]
    assert cfg.apis["sample-api"].subscription_query_param_names == ["sample-key"]
    assert sorted(cfg.apis["sample-api"].operations) == ["createwidget", "health"]
    assert cfg.backends["sample-backend"].authorization_scheme == "Bearer"
    assert cfg.backends["sample-backend"].authorization_parameter == "{{backend-secret}}"
    assert cfg.named_values["backend-secret"].value_from_key_vault is not None
    assert any(item.status == "adapted" and item.feature == "value_from_key_vault" for item in result.diagnostics)


def test_config_from_tofu_show_json_imports_azurerm_service_subset() -> None:
    tf = _tf_json(
        [
            {
                "address": "azurerm_api_management.this",
                "type": "azurerm_api_management",
                "name": "this",
                "values": {
                    "name": "demo-apim",
                    "public_network_access_enabled": False,
                    "virtual_network_type": "Internal",
                    "hostname_configuration": [
                        {
                            "proxy": [
                                {
                                    "host_name": "api.example.test",
                                    "default_ssl_binding": True,
                                    "negotiate_client_certificate": True,
                                }
                            ],
                            "management": [{"host_name": "mgmt.example.test"}],
                        }
                    ],
                },
            }
        ]
    )

    cfg = config_from_tofu_show_json(tf)

    assert cfg.service.name == "demo-apim"
    assert cfg.service.display_name == "demo-apim"
    assert cfg.service.public_network_access_enabled is False
    assert cfg.service.virtual_network_type == "Internal"
    assert [item.host_name for item in cfg.service.hostname_configurations] == [
        "mgmt.example.test",
        "api.example.test",
    ]
    assert cfg.service.hostname_configurations[1].default_ssl_binding is True
    assert cfg.client_certificate.mode == ClientCertificateMode.Optional


def test_config_from_tofu_show_json_imports_api_schemas_and_operation_metadata() -> None:
    tf = _tf_json(
        [
            {
                "address": "azurerm_api_management_api.weather",
                "type": "azurerm_api_management_api",
                "name": "weather",
                "values": {"name": "weather", "path": "weather", "service_url": http_url("weather-upstream")},
            },
            {
                "address": "azurerm_api_management_api_schema.weather_response",
                "type": "azurerm_api_management_api_schema",
                "name": "weather_response",
                "values": {
                    "api_name": "weather",
                    "schema_id": "WeatherResponse",
                    "content_type": "application/json",
                    "value": '{"type":"object","properties":{"temperature":{"type":"number"}}}',
                },
            },
            {
                "address": "azurerm_api_management_api_operation.current",
                "type": "azurerm_api_management_api_operation",
                "name": "current",
                "values": {
                    "api_name": "weather",
                    "operation_id": "current",
                    "method": "GET",
                    "url_template": "/current/{city}",
                    "description": "Get current weather",
                    "template_parameter": [
                        {
                            "name": "city",
                            "required": True,
                            "type": "string",
                            "description": "City slug",
                        }
                    ],
                    "request": [
                        {
                            "description": "Optional request metadata",
                            "header": [
                                {
                                    "name": "x-region",
                                    "required": False,
                                    "type": "string",
                                    "description": "Preferred region",
                                }
                            ],
                            "query_parameter": [
                                {
                                    "name": "units",
                                    "required": False,
                                    "type": "string",
                                    "values": ["metric", "imperial"],
                                }
                            ],
                        }
                    ],
                    "response": [
                        {
                            "status_code": 200,
                            "description": "Weather payload",
                            "representation": [
                                {
                                    "content_type": "application/json",
                                    "schema_id": "WeatherResponse",
                                    "type_name": "WeatherResponse",
                                    "example": [{"name": "ok", "value": {"temperature": 21}}],
                                }
                            ],
                        }
                    ],
                },
            },
        ]
    )

    cfg = config_from_tofu_show_json(tf)
    api = cfg.apis["weather"]
    operation = api.operations["current"]
    schema = api.schemas["WeatherResponse"]

    assert schema.content_type == "application/json"
    assert "temperature" in (schema.value or "")
    assert operation.description == "Get current weather"
    assert operation.template_parameters[0].name == "city"
    assert operation.request is not None
    assert operation.request.headers[0].name == "x-region"
    assert operation.request.query_parameters[0].values == ["metric", "imperial"]
    assert operation.responses[0].status_code == 200
    assert operation.responses[0].representations[0].schema_id == "WeatherResponse"
    assert operation.responses[0].representations[0].examples[0].name == "ok"


def test_config_from_tofu_show_json_imports_tags_and_tag_links() -> None:
    tf = _tf_json(
        [
            {
                "address": "azurerm_api_management_product.starter",
                "type": "azurerm_api_management_product",
                "name": "starter",
                "values": {"product_id": "starter", "display_name": "Starter", "subscription_required": True},
            },
            {
                "address": "azurerm_api_management_api.weather",
                "type": "azurerm_api_management_api",
                "name": "weather",
                "values": {"name": "weather", "path": "weather", "service_url": http_url("weather-upstream")},
            },
            {
                "address": "azurerm_api_management_api_operation.current",
                "type": "azurerm_api_management_api_operation",
                "name": "current",
                "values": {
                    "api_name": "weather",
                    "operation_id": "current",
                    "method": "GET",
                    "url_template": "/current",
                },
            },
            {
                "address": "azurerm_api_management_tag.starter",
                "type": "azurerm_api_management_tag",
                "name": "starter",
                "values": {"name": "starter", "display_name": "Starter"},
            },
            {
                "address": "azurerm_api_management_api_tag.weather",
                "type": "azurerm_api_management_api_tag",
                "name": "weather",
                "values": {"api_id": "/subscriptions/test/apis/weather", "name": "starter"},
            },
            {
                "address": "azurerm_api_management_product_tag.starter",
                "type": "azurerm_api_management_product_tag",
                "name": "starter",
                "values": {"api_management_product_id": "/subscriptions/test/products/starter", "name": "starter"},
            },
            {
                "address": "azurerm_api_management_api_operation_tag.current",
                "type": "azurerm_api_management_api_operation_tag",
                "name": "current",
                "values": {
                    "api_operation_id": "/subscriptions/test/apis/weather/operations/current",
                    "name": "featured",
                    "display_name": "Featured",
                },
            },
        ]
    )

    result = import_from_tofu_show_json(tf)
    cfg = result.config

    assert cfg.tags["starter"].display_name == "Starter"
    assert cfg.tags["featured"].display_name == "Featured"
    assert cfg.apis["weather"].tags == ["starter"]
    assert cfg.products["starter"].tags == ["starter"]
    assert cfg.apis["weather"].operations["current"].tags == ["featured"]

    report = build_compat_report(tf)
    assert report["config_summary"]["tags"] == 2
    supported_features = {item["feature"] for item in report["supported"]}
    assert "tag" in supported_features
    assert "tag:starter" in supported_features
    assert "tag:featured" in supported_features


def test_config_from_tofu_show_json_imports_groups_and_product_group_links() -> None:
    tf = _tf_json(
        [
            {
                "address": "azurerm_api_management_product.starter",
                "type": "azurerm_api_management_product",
                "name": "starter",
                "values": {"product_id": "starter", "display_name": "Starter", "subscription_required": True},
            },
            {
                "address": "azurerm_api_management_group.developers",
                "type": "azurerm_api_management_group",
                "name": "developers",
                "values": {
                    "name": "developers",
                    "display_name": "Developers",
                    "description": "Internal developers",
                    "type": "custom",
                },
            },
            {
                "address": "azurerm_api_management_product_group.starter",
                "type": "azurerm_api_management_product_group",
                "name": "starter",
                "values": {"product_id": "/subscriptions/test/products/starter", "group_name": "developers"},
            },
        ]
    )

    result = import_from_tofu_show_json(tf)
    cfg = result.config

    assert cfg.groups["developers"].name == "Developers"
    assert cfg.groups["developers"].description == "Internal developers"
    assert cfg.products["starter"].groups == ["developers"]

    report = build_compat_report(tf)
    assert report["config_summary"]["groups"] == 1
    supported_features = {item["feature"] for item in report["supported"]}
    assert "group" in supported_features
    assert "group:developers" in supported_features


def test_config_from_tofu_show_json_imports_api_revisions_and_releases_metadata() -> None:
    tf = _tf_json(
        [
            {
                "address": "azurerm_api_management_api.weather_rev1",
                "type": "azurerm_api_management_api",
                "name": "weather_rev1",
                "values": {
                    "name": "weather",
                    "revision": "1",
                    "path": "weather-v1",
                    "service_url": http_url("weather-upstream-v1"),
                    "revision_description": "Initial revision",
                    "is_current": False,
                    "is_online": False,
                },
            },
            {
                "address": "azurerm_api_management_api.weather_rev2",
                "type": "azurerm_api_management_api",
                "name": "weather_rev2",
                "values": {
                    "name": "weather",
                    "revision": "2",
                    "path": "weather",
                    "service_url": http_url("weather-upstream-v2"),
                    "revision_description": "Current revision",
                    "source_api_id": "/subscriptions/test/apis/weather;rev=1",
                    "is_current": True,
                    "is_online": True,
                },
            },
            {
                "address": "azurerm_api_management_api_release.public",
                "type": "azurerm_api_management_api_release",
                "name": "public",
                "values": {
                    "name": "public",
                    "api_id": "/subscriptions/test/apis/weather;rev=2",
                    "notes": "Shipped publicly",
                },
            },
        ]
    )

    result = import_from_tofu_show_json(tf)
    cfg = result.config
    api = cfg.apis["weather"]

    assert api.path == "weather"
    assert api.upstream_base_url == http_url("weather-upstream-v2")
    assert api.revision == "2"
    assert api.is_current is True
    assert api.is_online is True
    assert api.revisions["1"].description == "Initial revision"
    assert api.revisions["2"].source_api_id == "/subscriptions/test/apis/weather;rev=1"
    assert api.releases["public"].revision == "2"
    assert api.releases["public"].notes == "Shipped publicly"

    report = build_compat_report(tf)
    assert report["config_summary"]["api_revisions"] == 2
    assert report["config_summary"]["api_releases"] == 1
    supported_features = {item["feature"] for item in report["supported"]}
    adapted_features = {item["feature"] for item in report["adapted"]}
    assert "release:public" in supported_features
    assert "revisions" in adapted_features


def test_config_from_tofu_show_json_imports_users_and_group_user_links() -> None:
    tf = _tf_json(
        [
            {
                "address": "azurerm_api_management_group.developers",
                "type": "azurerm_api_management_group",
                "name": "developers",
                "values": {"name": "developers", "display_name": "Developers", "type": "custom"},
            },
            {
                "address": "azurerm_api_management_user.alice",
                "type": "azurerm_api_management_user",
                "name": "alice",
                "values": {
                    "user_id": "alice",
                    "email": "alice@example.com",
                    "first_name": "Alice",
                    "last_name": "Dev",
                    "note": "Internal developer",
                    "state": "active",
                    "confirmation": "invite",
                    "password": "ignored-locally",
                },
            },
            {
                "address": "azurerm_api_management_group_user.alice",
                "type": "azurerm_api_management_group_user",
                "name": "alice",
                "values": {"group_name": "developers", "user_id": "alice"},
            },
        ]
    )

    result = import_from_tofu_show_json(tf)
    cfg = result.config

    assert cfg.users["alice"].email == "alice@example.com"
    assert cfg.users["alice"].first_name == "Alice"
    assert cfg.users["alice"].last_name == "Dev"
    assert cfg.users["alice"].state == "active"
    assert cfg.groups["developers"].users == ["alice"]
    assert any(item.status == "adapted" and item.feature == "password" for item in result.diagnostics)

    report = build_compat_report(tf)
    assert report["config_summary"]["users"] == 1
    supported_features = {item["feature"] for item in report["supported"]}
    adapted_features = {item["feature"] for item in report["adapted"]}
    assert "user" in supported_features
    assert "user:alice" in supported_features
    assert "password" in adapted_features


def test_config_from_tofu_show_json_imports_loggers_and_diagnostics() -> None:
    tf = _tf_json(
        [
            {
                "address": "azurerm_api_management_logger.appinsights",
                "type": "azurerm_api_management_logger",
                "name": "appinsights",
                "values": {
                    "name": "appinsights",
                    "resource_id": "/subscriptions/test/resourceGroups/rg/providers/Microsoft.Insights/components/demo",
                    "description": "Primary telemetry sink",
                    "buffered": True,
                    "application_insights": [
                        {
                            "instrumentation_key": "ikey-secret",
                            "connection_string": "InstrumentationKey=ikey-secret;IngestionEndpoint=https://example.test/",
                        }
                    ],
                },
            },
            {
                "address": "azurerm_api_management_diagnostic.appinsights",
                "type": "azurerm_api_management_diagnostic",
                "name": "appinsights",
                "values": {
                    "identifier": "applicationinsights",
                    "api_management_logger_id": "/subscriptions/test/resourceGroups/rg/providers/Microsoft.ApiManagement/service/demo/loggers/appinsights",
                    "sampling_percentage": 5.0,
                    "always_log_errors": True,
                    "log_client_ip": True,
                    "verbosity": "verbose",
                    "http_correlation_protocol": "W3C",
                    "frontend_request": [
                        {
                            "body_bytes": 32,
                            "headers_to_log": ["content-type", "accept"],
                            "data_masking": [
                                {
                                    "headers": [{"mode": "Mask", "value": "authorization"}],
                                    "query_params": [{"mode": "Hide", "value": "sig"}],
                                }
                            ],
                        }
                    ],
                },
            },
        ]
    )

    result = import_from_tofu_show_json(tf)
    cfg = result.config

    assert cfg.loggers["appinsights"].logger_type == "application_insights"
    assert cfg.loggers["appinsights"].application_insights is not None
    assert cfg.loggers["appinsights"].application_insights.instrumentation_key == "ikey-secret"
    assert cfg.diagnostics["applicationinsights"].logger_id == "appinsights"
    assert cfg.diagnostics["applicationinsights"].sampling_percentage == 5.0
    assert cfg.diagnostics["applicationinsights"].frontend_request is not None
    assert cfg.diagnostics["applicationinsights"].frontend_request.headers_to_log == ["content-type", "accept"]
    assert cfg.diagnostics["applicationinsights"].frontend_request.data_masking is not None
    assert cfg.diagnostics["applicationinsights"].frontend_request.data_masking.headers[0].value == "authorization"
    assert cfg.diagnostics["applicationinsights"].frontend_request.data_masking.query_params[0].mode == "Hide"

    report = build_compat_report(tf)
    assert report["config_summary"]["loggers"] == 1
    assert report["config_summary"]["diagnostics"] == 1
    supported_features = {item["feature"] for item in report["supported"]}
    adapted_features = {item["feature"] for item in report["adapted"]}
    assert "logger" in supported_features
    assert "diagnostic" in supported_features
    assert "application_insights" in adapted_features
    assert "runtime_settings" in adapted_features


@pytest.mark.contract("TF-COMPAT-REPORT")
def test_compat_report_is_green_for_supported_fixture() -> None:
    fixture = Path(__file__).parent / "fixtures" / "tofu_show" / "sample.json"
    payload = json.loads(fixture.read_text(encoding="utf-8"))

    report = build_compat_report(payload)

    assert report["unsupported"] == []
    assert report["supported"]
    assert report["adapted"]


def test_compat_report_detects_azapi_service_and_child_resources() -> None:
    tf = _tf_json(
        [
            {
                "address": "azapi_resource.service",
                "type": "azapi_resource",
                "name": "service",
                "values": {
                    "name": "demo-apim",
                    "type": "Microsoft.ApiManagement/service@2025-03-01-preview",
                    "body": {
                        "properties": {
                            "publicNetworkAccess": "Disabled",
                            "virtualNetworkType": "Internal",
                            "enableClientCertificate": True,
                            "hostnameConfigurations": [
                                {
                                    "type": "Proxy",
                                    "hostName": "api.example.test",
                                    "defaultSslBinding": True,
                                    "negotiateClientCertificate": True,
                                }
                            ],
                            "customProperties": {
                                "Microsoft.WindowsAzure.ApiManagement.Gateway.Protocols.Server.Http2": "true"
                            },
                        },
                        "sku": {"name": "Developer", "capacity": 1},
                    },
                },
            },
            {
                "address": "azapi_resource.api",
                "type": "azapi_resource",
                "name": "weather",
                "values": {
                    "name": "weather",
                    "type": "Microsoft.ApiManagement/service/apis@2025-03-01-preview",
                    "body": {"properties": {"path": "weather"}},
                },
            },
            {
                "address": "azapi_resource.api_policy",
                "type": "azapi_resource",
                "name": "policy",
                "values": {
                    "name": "policy",
                    "parent_id": "/subscriptions/test/resourceGroups/rg/providers/Microsoft.ApiManagement/service/demo-apim/apis/weather",
                    "type": "Microsoft.ApiManagement/service/apis/policies@2025-03-01-preview",
                    "body": {
                        "properties": {
                            "format": "xml",
                            "value": '<policies><inbound><set-header name="x-demo" exists-action="override"><value>ok</value></set-header></inbound><backend /><outbound /><on-error /></policies>',
                        }
                    },
                },
            },
        ]
    )

    report = build_compat_report(tf)
    adapted_features = {item["feature"] for item in report["adapted"]}
    unsupported_features = {item["feature"] for item in report["unsupported"]}
    supported_features = {item["feature"] for item in report["supported"]}

    assert {
        "properties.publicNetworkAccess",
        "properties.virtualNetworkType",
        "properties.enableClientCertificate",
        "properties.hostnameConfigurations",
    }.issubset(adapted_features)
    assert {"properties.customProperties", "sku", "azapi_import"}.issubset(unsupported_features)
    assert "set-header" in supported_features
    assert "value" in supported_features


def test_imported_subscription_key_parameter_names_are_honored_by_gateway() -> None:
    fixture = Path(__file__).parent / "fixtures" / "tofu_show" / "sample.json"
    payload = json.loads(fixture.read_text(encoding="utf-8"))
    cfg = config_from_tofu_show_json(payload)
    cfg.apis["sample-api"].policies_xml = None
    cfg.apis["sample-api"].operations["health"].policies_xml = None
    cfg.routes = cfg.materialize_routes()

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url == httpx.URL("https://backend.example.test/api/health")
        return httpx.Response(200, json={"ok": True})

    app = create_app(config=cfg, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))

    with TestClient(app) as client:
        resp = client.get("/sample/health", headers={"X-Sample-Key": "sample-primary", "x-api-version": "v1"})

    assert resp.status_code == 200


def test_management_import_keeps_imported_service_metadata() -> None:
    tf = _tf_json(
        [
            {
                "address": "azapi_resource.service",
                "type": "azapi_resource",
                "name": "service",
                "values": {
                    "name": "demo-apim",
                    "type": "Microsoft.ApiManagement/service@2025-03-01-preview",
                    "body": {
                        "properties": {
                            "publicNetworkAccess": "Disabled",
                            "virtualNetworkType": "Internal",
                            "hostnameConfigurations": [{"type": "Proxy", "hostName": "api.example.test"}],
                        }
                    },
                },
            }
        ]
    )

    app = create_app(
        config=GatewayConfig(
            service={"name": "current-sim", "display_name": "Current Simulator"},
            allow_anonymous=True,
            network_security={"private_peer_cidrs": ["127.0.0.0/8"]},
            control_plane=ControlPlaneConfig(enabled=True),
            routes=[RouteConfig(name="bootstrap", path_prefix="/", upstream_base_url=http_url("bootstrap"))],
        )
    )

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        imported = client.post(
            "/apim/management/import/tofu-show",
            headers=OPERATOR,
            json=tf,
        )
        assert imported.status_code == 200

        service = client.get("/apim/management/service", headers=OPERATOR)

    assert service.status_code == 200
    assert service.json()["name"] == "demo-apim"
    assert service.json()["display_name"] == "demo-apim"
    assert service.json()["public_network_access_enabled"] is False
    assert service.json()["virtual_network_type"] == "Internal"
    assert service.json()["hostname_configurations"] == [
        {
            "type": "Proxy",
            "host_name": "api.example.test",
            "negotiate_client_certificate": False,
            "default_ssl_binding": False,
        }
    ]


def test_compat_report_classifies_policy_parity_v2_cache_modes() -> None:
    tf = _tf_json(
        [
            {
                "address": "azurerm_api_management_api_policy.cachey",
                "type": "azurerm_api_management_api_policy",
                "name": "cachey",
                "values": {
                    "api_name": "sample",
                    "xml_content": """\
<policies>
  <inbound>
    <cache-lookup vary-by-developer="false" vary-by-developer-groups="false" caching-type="prefer-external">
      <vary-by-query-parameter>version</vary-by-query-parameter>
    </cache-lookup>
    <cache-lookup-value key="demo" variable-name="value" caching-type="external" />
    <rate-limit-by-key calls="10" renewal-period="60" counter-key="demo" />
    <quota-by-key calls="100" bandwidth="4000" renewal-period="300" counter-key="demo" />
  </inbound>
  <backend />
  <outbound>
    <cache-store duration="60" />
    <cache-store-value key="demo" value="x" duration="60" />
  </outbound>
  <on-error>
    <cache-remove-value key="demo" />
  </on-error>
</policies>
""",
                },
            }
        ]
    )

    report = build_compat_report(tf)
    adapted_features = {item["feature"] for item in report["adapted"]}
    unsupported_features = {item["feature"] for item in report["unsupported"]}
    supported_features = {item["feature"] for item in report["supported"]}

    assert "cache-lookup.caching-type" in adapted_features
    assert "cache-lookup-value.caching-type" in unsupported_features
    assert "quota-by-key.bandwidth" in unsupported_features
    assert {"rate-limit-by-key", "cache-store", "cache-store-value", "cache-remove-value"}.issubset(supported_features)


def test_compat_report_derives_policy_support_from_the_gateway_parsers() -> None:
    from app.compat_report import _analyze_policy_xml

    xml = """<policies>
      <inbound>
        <cors terminate-unmatched-request="true"><allowed-origins><origin>https://a.example</origin></allowed-origins>
          <allowed-methods><method>GET</method></allowed-methods><expose-headers><header>X-A</header></expose-headers></cors>
        <validate-azure-ad-token tenant-id="t"><client-application-ids><application-id>c</application-id></client-application-ids></validate-azure-ad-token>
        <validate-content unspecified-content-type-action="prevent" max-size="10" size-exceeded-action="prevent">
          <content type="application/json" validate-as="json" action="prevent" /></validate-content>
        <llm-token-limit counter-key="k" tokens-per-minute="10" />
        <llm-emit-token-metric><dimension name="API ID" /></llm-emit-token-metric>
        <invented-policy />
      </inbound>
      <backend><retry condition="@(context.Response != null && context.Response.StatusCode == 429)" count="1" interval="1"><forward-request /></retry></backend>
    </policies>"""
    diagnostics = _analyze_policy_xml(xml, "api:x")
    unsupported = {item.feature for item in diagnostics if item.status == "unsupported"}
    assert unsupported == {"invented-policy"}


def test_import_maps_global_schemas_for_validate_content() -> None:
    tf = _tf_json(
        [
            {
                "address": "azurerm_api_management_global_schema.calc",
                "type": "azurerm_api_management_global_schema",
                "name": "calc",
                "values": {
                    "schema_id": "token-cost-calculation-validation",
                    "type": "json",
                    "value": '{"type":"object"}',
                    "description": "Calculation request",
                },
            },
            {
                "address": "azurerm_api_management_global_schema.empty",
                "type": "azurerm_api_management_global_schema",
                "name": "empty",
                "values": {"schema_id": "no-value", "type": "xml", "value": None},
            },
        ]
    )
    result = import_from_tofu_show_json(tf)
    schema = result.config.global_schemas["token-cost-calculation-validation"]
    assert (schema.type, schema.value, schema.description) == ("json", '{"type":"object"}', "Calculation request")
    assert "no-value" not in result.config.global_schemas
    assert any(item.scope == "global-schema:no-value" for item in result.diagnostics)


def test_import_maps_an_azapi_mcp_pass_through_api_and_its_policy() -> None:
    policy = (
        '<policies><inbound><base /><set-backend-service backend-id="pce-mcp-aca" /></inbound>'
        '<backend><forward-request buffer-response="false" /></backend><outbound><base /></outbound></policies>'
    )
    tf = _tf_json(
        [
            {
                "address": "azapi_resource.mcp_ingress",
                "type": "azapi_resource",
                "name": "mcp_ingress",
                "values": {
                    "type": "Microsoft.ApiManagement/service/apis@2025-09-01-preview",
                    "name": "pce-mcp-ingress",
                    "body": {
                        "properties": {
                            "type": "mcp",
                            "path": "",
                            "displayName": "PCE MCP Ingress",
                            "protocols": ["https"],
                            "backendId": "pce-mcp-aca",
                            "subscriptionRequired": False,
                            "mcpProperties": {
                                "transportType": "streamable",
                                "endpoints": {"message": {"name": "message", "uriTemplate": "/mcp"}},
                            },
                        }
                    },
                },
            },
            {
                "address": "azurerm_api_management_backend.mcp",
                "type": "azurerm_api_management_backend",
                "name": "mcp",
                "values": {"name": "pce-mcp-aca", "protocol": "http", "url": http_url("mcp-server:8080")},
            },
            {
                "address": "azurerm_api_management_api_policy.mcp",
                "type": "azurerm_api_management_api_policy",
                "name": "mcp",
                "values": {"api_name": "pce-mcp-ingress", "xml_content": policy},
            },
        ]
    )
    result = import_from_tofu_show_json(tf)
    api = result.config.apis["pce-mcp-ingress"]
    assert (api.path, api.backend, api.upstream_base_url) == ("", "pce-mcp-aca", http_url("mcp-server:8080"))
    assert {(op.method, op.url_template) for op in api.operations.values()} == {
        ("POST", "/mcp"),
        ("GET", "/mcp"),
        ("DELETE", "/mcp"),
    }
    assert api.policies_xml == policy
    assert any(item.feature == "mcp" and item.status == "adapted" for item in result.diagnostics)
    assert not any(item.feature == "azapi_import" for item in result.diagnostics)


def test_import_keys_backends_by_apim_name_not_terraform_label() -> None:
    policy = '<policies><inbound><set-backend-service backend-id="pce-api-aca" /></inbound></policies>'
    tf = _tf_json(
        [
            {
                "address": "azurerm_api_management_backend.internal_api",
                "type": "azurerm_api_management_backend",
                "name": "internal_api",
                "values": {"name": "pce-api-aca", "protocol": "http", "url": http_url("api:8080")},
            },
            {
                "address": "azurerm_api_management_api.internal_api",
                "type": "azurerm_api_management_api",
                "name": "internal_api",
                "values": {"name": "pce-internal-api", "path": "internal-api", "service_url": http_url("api:8080")},
            },
            {
                "address": "azurerm_api_management_api_policy.internal_api",
                "type": "azurerm_api_management_api_policy",
                "name": "internal_api",
                "values": {"api_name": "pce-internal-api", "xml_content": policy},
            },
        ]
    )
    cfg = import_from_tofu_show_json(tf).config
    assert set(cfg.backends) == {"pce-api-aca"}
    assert cfg.apis["pce-internal-api"].policies_xml == policy


def test_import_maps_backend_tls_and_product_subscription_limits() -> None:
    tf = _tf_json(
        [
            {
                "address": "azurerm_api_management_backend.bff",
                "type": "azurerm_api_management_backend",
                "name": "bff",
                "values": {
                    "name": "pce-token-cost-bff",
                    "protocol": "http",
                    "url": "https://bff.internal.example.test",
                    "tls": [{"validate_certificate_chain": False, "validate_certificate_name": True}],
                },
            },
            {
                "address": "azurerm_api_management_product.internal",
                "type": "azurerm_api_management_product",
                "name": "internal",
                "values": {
                    "product_id": "pce-token-cost-internal",
                    "display_name": "Internal",
                    "description": "One BFF subscription",
                    "subscription_required": True,
                    "approval_required": True,
                    "subscriptions_limit": 1,
                },
            },
        ]
    )
    cfg = import_from_tofu_show_json(tf).config
    backend = cfg.backends["pce-token-cost-bff"]
    assert (backend.verify_certificate_chain, backend.verify_certificate_name) == (False, True)
    product = cfg.products["pce-token-cost-internal"]
    assert (product.subscriptions_limit, product.description) == (1, "One BFF subscription")


def test_import_maps_api_scoped_diagnostics() -> None:
    tf = _tf_json(
        [
            {
                "address": "azurerm_api_management_api.reader",
                "type": "azurerm_api_management_api",
                "name": "reader",
                "values": {"name": "pce-conversations-reader", "path": "conversations", "service_url": http_url("api")},
            },
            {
                "address": "azurerm_api_management_api_diagnostic.reader",
                "type": "azurerm_api_management_api_diagnostic",
                "name": "reader",
                "values": {
                    "identifier": "applicationinsights",
                    "api_name": "pce-conversations-reader",
                    "sampling_percentage": 0,
                    "always_log_errors": False,
                    "log_client_ip": False,
                    "verbosity": "error",
                    "frontend_request": [{"body_bytes": 0, "headers_to_log": []}],
                },
            },
        ]
    )
    cfg = import_from_tofu_show_json(tf).config
    diagnostic = cfg.diagnostics["pce-conversations-reader:applicationinsights"]
    assert (diagnostic.api_id, diagnostic.verbosity, diagnostic.sampling_percentage) == (
        "pce-conversations-reader",
        "error",
        0.0,
    )
    assert diagnostic.log_client_ip is False


def test_import_reports_apim_resource_types_it_does_not_handle() -> None:
    tf = _tf_json(
        [
            {
                "address": "azurerm_api_management_redis_cache.semantic",
                "type": "azurerm_api_management_redis_cache",
                "name": "semantic",
                "values": {"name": "apim-semantic-cache"},
            },
            {
                "address": "azurerm_api_management_custom_domain.this",
                "type": "azurerm_api_management_custom_domain",
                "name": "this",
                "values": {},
            },
            {
                "address": "azurerm_storage_account.unrelated",
                "type": "azurerm_storage_account",
                "name": "unrelated",
                "values": {},
            },
        ]
    )
    reported = {(item.feature, item.status) for item in import_from_tofu_show_json(tf).diagnostics}
    assert ("azurerm_api_management_redis_cache", "adapted") in reported
    assert ("azurerm_api_management_custom_domain", "unsupported") in reported
    assert not any(feature == "azurerm_storage_account" for feature, _ in reported)


def _subscription_required_api(name: str, value: bool) -> dict:
    return {
        "address": f"azurerm_api_management_api.{name}",
        "type": "azurerm_api_management_api",
        "name": name,
        "values": {
            "name": name,
            "path": name,
            "service_url": http_url("upstream"),
            "subscription_required": value,
        },
    }


def _subscription_required_operation(api_name: str) -> dict:
    return {
        "address": f"azurerm_api_management_api_operation.{api_name}",
        "type": "azurerm_api_management_api_operation",
        "name": api_name,
        "values": {"api_name": api_name, "operation_id": "get", "method": "GET", "url_template": "/"},
    }


def test_import_maps_azurerm_api_subscription_required_and_the_gateway_enforces_it() -> None:
    """subscription_required = true needs a key for the API; false is open even though keys are required.

    https://learn.microsoft.com/en-us/azure/api-management/api-management-subscriptions
    """
    tf = _tf_json(
        [
            _subscription_required_api("locked", True),
            _subscription_required_operation("locked"),
            _subscription_required_api("public", False),
            _subscription_required_operation("public"),
            {
                "address": "azurerm_api_management_subscription.locked",
                "type": "azurerm_api_management_subscription",
                "name": "locked",
                "values": {
                    "subscription_id": "locked-sub",
                    "display_name": "Locked",
                    "primary_key": "locked-primary",
                    "secondary_key": "locked-secondary",
                    "api_id": "/subscriptions/test/apis/locked",
                },
            },
        ]
    )
    cfg = config_from_tofu_show_json(tf)
    assert cfg.subscription.required is True
    assert cfg.apis["locked"].subscription_required is True
    assert cfg.apis["public"].subscription_required is False

    app = create_app(
        config=cfg,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, json={}))),
    )
    with TestClient(app) as client:
        assert client.get("/locked/").status_code == 401
        assert client.get("/locked/", headers={"Ocp-Apim-Subscription-Key": "locked-primary"}).status_code == 200
        assert client.get("/public/").status_code == 200
        assert client.get("/public/", headers={"Ocp-Apim-Subscription-Key": "not-a-key"}).status_code == 200


def test_import_maps_azapi_mcp_api_subscription_required() -> None:
    def mcp_api(name: str, value: bool) -> dict:
        return {
            "address": f"azapi_resource.{name}",
            "type": "azapi_resource",
            "name": name,
            "values": {
                "type": "Microsoft.ApiManagement/service/apis@2025-09-01-preview",
                "name": name,
                "body": {
                    "properties": {
                        "type": "mcp",
                        "path": name,
                        "serviceUrl": http_url("mcp-server:8080"),
                        "subscriptionRequired": value,
                        "mcpProperties": {"endpoints": {"message": {"name": "message", "uriTemplate": "/mcp"}}},
                    }
                },
            },
        }

    cfg = config_from_tofu_show_json(_tf_json([mcp_api("open-mcp", False), mcp_api("keyed-mcp", True)]))
    assert cfg.apis["open-mcp"].subscription_required is False
    assert cfg.apis["keyed-mcp"].subscription_required is True
    assert {route.api_id: route.subscription_required for route in cfg.routes} == {
        "open-mcp": False,
        "keyed-mcp": True,
    }


def test_import_maps_azapi_bearer_subscription_key_setting() -> None:
    """Only azapi can carry `subscriptionKeyParameterNames.bearer`; azurerm has no argument for it."""

    def mcp_api(name: str, names: dict | None) -> dict:
        properties = {
            "type": "mcp",
            "path": name,
            "serviceUrl": http_url("mcp-server:8080"),
            "mcpProperties": {"endpoints": {"message": {"name": "message", "uriTemplate": "/mcp"}}},
        }
        if names is not None:
            properties["subscriptionKeyParameterNames"] = names
        return {
            "address": f"azapi_resource.{name}",
            "type": "azapi_resource",
            "name": name,
            "values": {
                "type": "Microsoft.ApiManagement/service/apis@2025-09-01-preview",
                "name": name,
                "body": {"properties": properties},
            },
        }

    cfg = config_from_tofu_show_json(
        _tf_json(
            [
                mcp_api("bearer-on", {"bearer": "enabled"}),
                mcp_api("bearer-off", {"bearer": "disabled"}),
                mcp_api("bearer-empty", {"bearer": ""}),
                mcp_api("bearer-unset", None),
            ]
        )
    )
    assert {api_id: api.subscription_key_bearer for api_id, api in cfg.apis.items()} == {
        "bearer-on": "enabled",
        "bearer-off": None,
        "bearer-empty": None,
        "bearer-unset": None,
    }
    assert {route.api_id for route in cfg.routes if route.subscription_key_bearer} == {"bearer-on"}


def test_an_imported_api_that_omits_subscription_required_requires_one() -> None:
    """Azure stores subscriptionRequired as true for an API created without it (observed 2026-12-05)."""
    tf = _tf_json(
        [
            {
                "address": "azurerm_api_management_api.weather",
                "type": "azurerm_api_management_api",
                "name": "weather",
                "values": {"name": "weather", "path": "weather", "service_url": http_url("upstream")},
            }
        ]
    )
    assert config_from_tofu_show_json(tf).apis["weather"].subscription_required is True
