"""Backend references fail at config load and management writes, as Azure does at policy save."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.config import GatewayConfig, validate_policy_config
from app.main import create_app

HEADERS = {"X-Apim-Tenant-Key": "t1"}
SET_BACKEND = '<policies><inbound><base /><set-backend-service backend-id="{id}" /></inbound></policies>'
SAFETY = '<policies><inbound><llm-content-safety backend-id="{id}" /></inbound></policies>'
LOOKUP = (
    '<policies><inbound><{tag} score-threshold="0.2" embeddings-backend-id="{id}" '
    'embeddings-backend-auth="system-assigned" /></inbound></policies>'
)


def _config(*, backends: dict[str, Any] | None = None, api: dict[str, Any] | None = None, **extra: Any) -> dict:
    return {
        "allow_anonymous": True,
        "tenant_access": {"enabled": True, "primary_key": "t1"},
        "workload_identity": {"mode": "demo"},
        "backends": backends or {},
        "apis": {
            "chat": {
                "name": "chat",
                "path": "chat",
                "upstream_base_url": "http://upstream.test",
                "operations": {"post": {"name": "post", "method": "POST", "url_template": "/x"}},
                **(api or {}),
            }
        },
        **extra,
    }


def _validate(**kwargs: Any) -> GatewayConfig:
    return validate_policy_config(GatewayConfig.model_validate(_config(**kwargs)))


KNOWN = {"known": {"url": "http://known.test"}}


@pytest.mark.parametrize(
    "policy",
    [
        SET_BACKEND.format(id="ghost"),
        SAFETY.format(id="ghost"),
        LOOKUP.format(tag="llm-semantic-cache-lookup", id="ghost"),
        LOOKUP.format(tag="azure-openai-semantic-cache-lookup", id="ghost"),
    ],
)
def test_api_policy_naming_an_unknown_backend_is_rejected_at_load(policy: str) -> None:
    with pytest.raises(
        ValueError, match=r"Invalid policy XML at API chat: unknown backend referenced by policy: ghost"
    ):
        _validate(backends=KNOWN, api={"policies_xml": policy})


def test_operation_policy_and_gateway_policy_unknown_backend_is_rejected() -> None:
    operation = {"operations": {"post": {"name": "post", "method": "POST", "url_template": "/x"}}}
    operation["operations"]["post"]["policies_xml"] = SET_BACKEND.format(id="ghost")
    with pytest.raises(
        ValueError, match=r"Invalid policy XML at operation chat:post: unknown backend referenced by policy: ghost"
    ):
        _validate(backends=KNOWN, api=operation)
    with pytest.raises(ValueError, match=r"Invalid policy XML at gateway: unknown backend referenced by policy: ghost"):
        _validate(backends=KNOWN, policies_xml=SET_BACKEND.format(id="ghost"))


def test_unknown_backend_in_a_policy_fragment_is_rejected() -> None:
    with pytest.raises(
        ValueError, match=r"Invalid policy fragment at route-it: unknown backend referenced by policy: ghost"
    ):
        _validate(
            backends=KNOWN,
            policy_fragments={"route-it": '<set-backend-service backend-id="ghost" />'},
        )


def test_zero_backends_still_rejects_a_reference() -> None:
    with pytest.raises(ValueError, match="ghost"):
        _validate(api={"policies_xml": SET_BACKEND.format(id="ghost")})


def test_known_expression_and_unresolvable_references_are_accepted() -> None:
    policy = (
        "<policies><inbound>"
        '<set-backend-service backend-id="known" />'
        '<set-backend-service backend-id="@(context.Variables[&quot;b&quot;])" />'
        '<set-backend-service backend-id="{{via-named}}" />'
        "</inbound></policies>"
    )
    cfg = _validate(
        backends=KNOWN,
        api={"policies_xml": policy},
        named_values={"via-named": {"value": "known"}},
    )
    assert "known" in cfg.backends


def test_named_value_backend_reference_is_resolved() -> None:
    policy = '<policies><inbound><set-backend-service backend-id="{{via-named}}" /></inbound></policies>'
    with pytest.raises(ValueError, match="Invalid policy XML at API chat: unknown backend referenced by policy: ghost"):
        _validate(
            backends=KNOWN,
            api={"policies_xml": policy},
            named_values={"via-named": {"value": "ghost"}},
        )


def test_api_backend_field_naming_a_missing_backend_is_rejected() -> None:
    with pytest.raises(ValueError, match=r"unknown backend referenced by API chat: ghost"):
        _validate(backends=KNOWN, api={"backend": "ghost"})
    assert _validate(backends=KNOWN, api={"backend": "known"}).apis["chat"].backend == "known"


def _client(**kwargs: Any) -> TestClient:
    return TestClient(create_app(config=GatewayConfig.model_validate(_config(**kwargs))))


def test_management_policy_write_with_unknown_backend_is_rejected() -> None:
    with _client(backends=KNOWN) as client:
        response = client.put(
            "/apim/management/policies/api/chat",
            headers=HEADERS,
            json={"xml": SET_BACKEND.format(id="ghost")},
        )
    assert response.status_code == 400
    assert "ghost" in response.text


def test_management_fragment_write_with_unknown_backend_is_rejected() -> None:
    with _client(backends=KNOWN) as client:
        response = client.put(
            "/apim/management/policy-fragments/route-it",
            headers=HEADERS,
            json={"xml": '<set-backend-service backend-id="ghost" />'},
        )
    assert response.status_code == 400
    assert "ghost" in response.text


def test_management_api_write_with_unknown_backend_is_rejected() -> None:
    with _client(backends=KNOWN) as client:
        response = client.put(
            "/apim/management/apis/other",
            headers=HEADERS,
            json={"name": "other", "path": "other", "upstream_base_url": "http://u.test", "backend": "ghost"},
        )
    assert response.status_code == 400
    assert "ghost" in response.text


def test_delete_backend_referenced_by_api_field_is_refused_until_cleared() -> None:
    with _client(backends=KNOWN, api={"backend": "known"}) as client:
        refused = client.delete("/apim/management/backends/known", headers=HEADERS)
        listing = client.get("/apim/management/backends", headers=HEADERS)
    assert refused.status_code == 409, refused.text
    assert "API chat" in refused.text
    assert [item["id"] for item in listing.json()] == ["known"]


def test_delete_backend_referenced_by_policy_is_refused_then_allowed_once_cleared() -> None:
    with _client(backends=KNOWN, api={"policies_xml": SET_BACKEND.format(id="known")}) as client:
        refused = client.delete("/apim/management/backends/known", headers=HEADERS)
        assert refused.status_code == 409, refused.text
        assert "known" in refused.text
        cleared = client.put(
            "/apim/management/policies/api/chat",
            headers=HEADERS,
            json={"xml": "<policies><inbound><base /></inbound></policies>"},
        )
        assert cleared.status_code == 200, cleared.text
        deleted = client.delete("/apim/management/backends/known", headers=HEADERS)
    assert deleted.status_code == 200, deleted.text


def test_delete_backend_referenced_by_policy_fragment_is_refused() -> None:
    config = {"route-it": '<set-backend-service backend-id="known" />'}
    with _client(backends=KNOWN, policy_fragments=config) as client:
        refused = client.delete("/apim/management/backends/known", headers=HEADERS)
    assert refused.status_code == 409, refused.text


def test_delete_backend_referenced_as_pool_member_is_refused() -> None:
    backends = {**KNOWN, "pool": {"type": "pool", "pool": [{"backend_id": "known"}]}}
    with _client(backends=backends) as client:
        refused = client.delete("/apim/management/backends/known", headers=HEADERS)
    assert refused.status_code == 409, refused.text


def test_delete_unreferenced_backend_succeeds() -> None:
    with _client(backends=KNOWN) as client:
        deleted = client.delete("/apim/management/backends/known", headers=HEADERS)
    assert deleted.status_code == 200


def test_delete_fragment_still_included_by_a_policy_is_refused() -> None:
    policy = '<policies><inbound><include-fragment fragment-id="frag" /></inbound></policies>'
    with _client(
        api={"policies_xml": policy},
        policy_fragments={"frag": "<set-header name='a' exists-action='override'><value>1</value></set-header>"},
    ) as client:
        refused = client.delete("/apim/management/policy-fragments/frag", headers=HEADERS)
        still_there = client.get("/apim/management/policy-fragments/frag", headers=HEADERS)
    assert refused.status_code == 400, refused.text
    assert still_there.status_code == 200


def test_delete_named_value_still_referenced_is_refused() -> None:
    policy = "<policies><inbound><set-header name='a' exists-action='override'><value>{{nv}}</value></set-header></inbound></policies>"
    with _client(api={"policies_xml": policy}, named_values={"nv": {"value": "x"}}) as client:
        refused = client.delete("/apim/management/named-values/nv", headers=HEADERS)
        still_there = client.get("/apim/management/named-values/nv", headers=HEADERS)
    assert refused.status_code == 400, refused.text
    assert still_there.status_code == 200
