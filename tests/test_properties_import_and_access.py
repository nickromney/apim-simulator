"""Properties of import, export, subscription checks and circuit-breaker rules.

Each test names the commit that fixed the bug it generalises.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from app.api_artifacts import export_artifact
from app.backend_pool import backend_failure_condition_matches
from app.config import (
    ApiConfig,
    BackendCircuitBreakerConfig,
    GatewayConfig,
    OperationConfig,
    RouteConfig,
    SubscriptionConfig,
)
from app.main import create_app
from app.openapi_export import build_openapi
from app.openapi_import import parse_api_import
from app.security import route_subscription_required
from app.terraform_import import config_from_tofu_show_json
from app.urls import http_url

_HTTP = settings(max_examples=40, deadline=None, suppress_health_check=[HealthCheck.too_slow])
_NAME = st.text(alphabet="abcdefghij", min_size=2, max_size=8)


# --- 0d2df32: a path parameter spelled in another case was exported as a query one ---


@st.composite
def _recased(draw: st.DrawFn, name: str) -> str:
    return "".join(char.upper() if draw(st.booleans()) else char.lower() for char in name)


@given(st.lists(_NAME, min_size=1, max_size=3, unique_by=str.lower), st.data())
def test_a_path_parameter_is_exported_under_the_spelling_in_its_template(names: list[str], data: st.DataObject) -> None:
    template_names = [data.draw(_recased(name)) for name in names]
    path = "/widgets/" + "/".join(f"{{{name}}}" for name in template_names)
    document = {
        "openapi": "3.0.3",
        "paths": {
            path: {
                "get": {
                    "parameters": [
                        {
                            "name": data.draw(_recased(name)),
                            "in": "path",
                            "required": True,
                            "schema": {"type": "integer"},
                        }
                        for name in names
                    ]
                }
            }
        },
    }
    imported = parse_api_import(content_format="openapi+json", content_value=json.dumps(document))
    api = ApiConfig(
        name="Widgets",
        path="widgets",
        upstream_base_url="http://backend.test",
        operations={
            operation.name: OperationConfig(
                name=operation.display_name,
                method=operation.method,
                url_template=operation.url_template,
                template_parameters=operation.template_parameters,
            )
            for operation in imported.operations
        },
    )

    exported = build_openapi(api)

    parameters = exported["paths"][path]["get"]["parameters"]
    assert sorted(parameters, key=lambda item: item["name"]) == sorted(
        [{"name": name, "in": "path", "required": True, "schema": {"type": "integer"}} for name in template_names],
        key=lambda item: item["name"],
    )
    restored = parse_api_import(content_format="openapi+json", content_value=json.dumps(exported))
    assert restored.operations[0].url_template == path
    assert export_artifact(GatewayConfig(apis={"widgets": api}), "widgets")["openapi"]["paths"] == exported["paths"]


# --- 0d2df32: an API imported with an empty path was given its name as a path --------


@given(_NAME, st.one_of(st.just("absent"), st.just(""), _NAME), _NAME)
def test_an_imported_api_keeps_the_path_it_was_given(name: str, path: str, operation: str) -> None:
    values: dict[str, Any] = {"name": name, "service_url": http_url("upstream")}
    if path != "absent":
        values["path"] = path
    resources = [
        {"type": "azurerm_api_management_api", "name": "api", "values": values},
        {
            "type": "azurerm_api_management_api_operation",
            "name": "operation",
            "values": {"api_name": name, "operation_id": operation, "url_template": f"/{operation}"},
        },
    ]

    config = config_from_tofu_show_json({"values": {"root_module": {"resources": resources}}})

    expected = name if path == "absent" else path
    assert config.apis[name].path == expected
    assert config.materialize_routes()[0].path_prefix == (f"/{expected}" if expected else "") + f"/{operation}"


# --- 87d0363: the 401 challenge named the operation, and a query key as a header -----
# --- 492ef25: an API's own subscription_required was ignored --------------------------

_SEGMENT = st.text(alphabet="abcxyz019", min_size=1, max_size=6)


@pytest.fixture(scope="module")
def keyed() -> Iterator[TestClient]:
    def api(required: bool) -> ApiConfig:
        return ApiConfig(
            name="Shop",
            path=f"shop-{required}".lower(),
            upstream_base_url="http://backend.test",
            subscription_required=required,
            operations={"item": OperationConfig(name="Item", method="GET", url_template="/items/{id}/{kind}")},
        )

    config = GatewayConfig.model_validate(
        {
            "allow_anonymous": True,
            "subscription": {
                "required": True,
                "subscriptions": {"s": {"id": "s", "name": "s", "keys": {"primary": "good", "secondary": "good2"}}},
            },
            "apis": {f"shop-{required}".lower(): api(required) for required in (True, False)},
        }
    )
    upstream = httpx.AsyncClient(transport=httpx.MockTransport(lambda _request: httpx.Response(200)))
    with TestClient(create_app(config=config, http_client=upstream)) as client:
        yield client


_KEY = st.sampled_from(["missing", "wrong-in-header", "empty-in-header", "wrong-in-query"])


@_HTTP
@given(_SEGMENT, _SEGMENT, _KEY)
def test_the_challenge_names_the_api_and_where_the_key_was_sent(
    keyed: TestClient, item: str, kind: str, key: str
) -> None:
    prefix = "/shop-true"
    sent = {"wrong-in-header": "wrong", "empty-in-header": ""}
    headers = {"Ocp-Apim-Subscription-Key": sent[key]} if key in sent else {}
    params = {"subscription-key": "wrong"} if key == "wrong-in-query" else {}

    refused = keyed.get(f"{prefix}/items/{item}/{kind}", headers=headers, params=params)

    name, kind_of_key = (
        ("subscription-key", "query") if key == "wrong-in-query" else ("Ocp-Apim-Subscription-Key", "header")
    )
    assert refused.status_code == 401
    assert refused.headers["www-authenticate"] == (
        f'AzureApiManagementKey realm="http://testserver{prefix}",name="{name}",type="{kind_of_key}"'
    )
    # A live APIM calls a key header sent empty an invalid key, not a missing one (observed 2026-12-05).
    problem = "missing" if key == "missing" else "invalid"
    assert refused.json()["message"].startswith(f"Access denied due to {problem} subscription key.")


@_HTTP
@given(
    _SEGMENT,
    st.sampled_from(["missing", "wrong-in-header", "wrong-in-query", "good"]),
    st.booleans(),
)
def test_an_api_that_says_whether_it_needs_a_subscription_is_believed(
    keyed: TestClient, item: str, key: str, required: bool
) -> None:
    headers = (
        {"Ocp-Apim-Subscription-Key": {"wrong-in-header": "wrong", "good": "good"}[key]}
        if key in {"wrong-in-header", "good"}
        else {}
    )
    params = {"subscription-key": "wrong"} if key == "wrong-in-query" else {}

    response = keyed.get(f"/shop-{required}/items/{item}/x".lower(), headers=headers, params=params)

    assert response.status_code == (200 if key == "good" or not required else 401)


@given(st.booleans(), st.one_of(st.none(), st.booleans()))
def test_an_apis_own_setting_wins_and_an_unset_one_follows_the_gateway(gateway: bool, api: bool | None) -> None:
    config = GatewayConfig(subscription=SubscriptionConfig(required=gateway))
    route = RouteConfig(name="r", path_prefix="/r", upstream_base_url="http://backend.test", subscription_required=api)

    assert route_subscription_required(config, route) is (gateway if api is None else api)
    assert route_subscription_required(config, None) is gateway


# --- An API imported without subscriptionRequired was left to the gateway-wide setting ---
#
# Azure stores true for an API created without the property (observed on a live
# Developer-tier APIM, 2026-12-05).

_STATED = st.sampled_from(["absent", True, False, "true", "false"])


@given(_NAME, _STATED, st.sampled_from(["azurerm", "azapi"]))
def test_an_imported_api_requires_a_subscription_unless_it_says_otherwise(
    name: str, stated: bool | str, provider: str
) -> None:
    if provider == "azurerm":
        values: dict[str, Any] = {"name": name, "path": name, "service_url": http_url("upstream")}
        if stated != "absent":
            values["subscription_required"] = stated
        resource = {"type": "azurerm_api_management_api", "name": "api", "values": values}
    else:
        properties: dict[str, Any] = {
            "type": "mcp",
            "path": name,
            "serviceUrl": http_url("upstream"),
            "mcpProperties": {"endpoints": {"message": {"name": "message", "uriTemplate": "/mcp"}}},
        }
        if stated != "absent":
            properties["subscriptionRequired"] = stated
        resource = {
            "type": "azapi_resource",
            "name": "api",
            "values": {
                "type": "Microsoft.ApiManagement/service/apis@2025-09-01-preview",
                "name": name,
                "body": {"properties": properties},
            },
        }

    config = config_from_tofu_show_json({"values": {"root_module": {"resources": [resource]}}})

    assert config.apis[name].subscription_required is (stated not in {False, "false"})


# --- 33f748d: any failed attempt tripped a breaker, whatever its rules said -----------

_RANGES = st.lists(
    st.tuples(st.integers(400, 599), st.integers(0, 60)).map(
        lambda pair: {"min": pair[0], "max": min(599, pair[0] + pair[1])}
    ),
    max_size=3,
)
_REASONS = st.lists(
    st.sampled_from(["Server errors", "Client errors", "server errors", "Timeout"]), max_size=2, unique=True
)


@given(_RANGES, _REASONS, st.integers(200, 599))
def test_a_status_counts_against_a_breaker_only_when_its_rules_name_it(
    ranges: list[dict[str, int]], reasons: list[str], status: int
) -> None:
    breaker = BackendCircuitBreakerConfig(status_code_ranges=ranges, error_reasons=reasons)
    in_range = (
        any(item["min"] <= status <= item["max"] for item in ranges) if ranges else status in {500, 502, 503, 504}
    )
    status_class = "server errors" if status >= 500 else "client errors" if status >= 400 else ""
    names_class = not reasons or status_class in {reason.lower() for reason in reasons}

    assert backend_failure_condition_matches(breaker, status) is (in_range and names_class)
