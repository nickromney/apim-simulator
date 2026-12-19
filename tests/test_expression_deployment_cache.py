"""context.Deployment is shared between contexts with the same values and follows a changed value at once.

The reference is a frozen copy of the construction from before the cache.
"""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest

from app.apim_expr import (
    _deployment,
    _ExpressionDeployment,
    _ExpressionGateway,
    build_expression_context,
    evaluate_apim_expression,
)
from app.policy import PolicyRequest


def _reference(variables: dict[str, Any]) -> _ExpressionDeployment:
    return _ExpressionDeployment(
        Region=str(variables.get("location") or "local"),
        GatewayId=str(variables.get("gateway_id") or "managed"),
        ServiceId=str(variables.get("service_id") or "apim-simulator"),
        ServiceName=str(variables.get("service_name") or "apim-simulator") + ".azure-api.net",
        Gateway=_ExpressionGateway(
            Id=str(variables.get("gateway_id") or "managed"),
            InstanceId=str(variables.get("gateway_id") or "managed"),
            IsManaged=variables.get("gateway_is_managed", True) is not False,
        ),
    )


def _request(variables: dict[str, Any]) -> PolicyRequest:
    return PolicyRequest(method="GET", path="/a", query={}, headers={}, variables=dict(variables))


_VARIABLES = [
    {},
    {"location": "West Europe", "gateway_id": "gw-1", "service_id": "svc", "service_name": "contoso"},
    {"location": "", "gateway_id": None, "service_name": 0, "gateway_is_managed": False},
    {"gateway_is_managed": None},
    {"gateway_is_managed": 0},
    {"location": 7, "gateway_id": 3.5, "service_id": True},
]


@pytest.mark.parametrize("variables", _VARIABLES)
def test_the_deployment_equals_the_uncached_construction(variables: dict[str, Any]) -> None:
    deployment = build_expression_context(_request(variables)).Deployment
    expected = _reference(variables)
    assert deployment == expected
    assert repr(deployment) == repr(expected)
    assert dataclasses.astuple(deployment) == dataclasses.astuple(expected)  # ty: ignore[invalid-argument-type] # a dataclass instance


def test_contexts_share_one_immutable_deployment_and_a_changed_value_gets_its_own() -> None:
    request = _request({"location": "a"})
    first = build_expression_context(request).Deployment
    assert build_expression_context(request).Deployment is first
    with pytest.raises(dataclasses.FrozenInstanceError):
        first.Region = "b"  # ty: ignore[invalid-assignment] # frozen on purpose
    request.variables["location"] = "b"
    assert evaluate_apim_expression("@(context.Deployment.Region)", build_expression_context(request)) == "b"
    request.variables["location"] = "a"
    assert evaluate_apim_expression("@(context.Deployment.Region)", build_expression_context(request)) == "a"
    # Certificates is a new dict on every read, never shared state.
    assert first.Certificates is not first.Certificates


def test_every_value_is_part_of_the_key() -> None:
    base = {"location": "r", "gateway_id": "g", "service_id": "s", "service_name": "n", "gateway_is_managed": True}
    seen = {build_expression_context(_request(base)).Deployment}
    for name, other in [
        ("location", "r2"),
        ("gateway_id", "g2"),
        ("service_id", "s2"),
        ("service_name", "n2"),
        ("gateway_is_managed", False),
    ]:
        deployment = build_expression_context(_request({**base, name: other})).Deployment
        assert deployment == _reference({**base, name: other})
        seen.add(deployment)
    assert len(seen) == 6


def test_the_cache_is_bounded_and_evicted_values_are_rebuilt() -> None:
    _deployment.cache_clear()
    try:
        for index in range(300):
            context = build_expression_context(_request({"location": f"region-{index}"}))
            assert context.Deployment == _reference({"location": f"region-{index}"})
        assert _deployment.cache_info().currsize == 256
        again = build_expression_context(_request({"location": "region-0"})).Deployment
        assert again == _reference({"location": "region-0"})
    finally:
        _deployment.cache_clear()


def test_a_graphql_resolver_still_has_no_deployment() -> None:
    request = _request({"_graphql_arguments": {}, "_graphql_parent": {}})
    assert build_expression_context(request).Deployment is None
