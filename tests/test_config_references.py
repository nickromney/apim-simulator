"""One enumeration of who refers to what in a gateway config.

Load-time validation asks it which targets are missing; management deletes ask
it who still refers to the resource being removed.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient
from management_auth import OPERATOR

from app.config import GatewayConfig, validate_policy_config
from app.config_references import Reference, missing_references, references, referrers
from app.main import create_app

HEADERS = OPERATOR
POLICY = (
    "<policies><inbound>"
    '<set-backend-service backend-id="known" />'
    '<include-fragment fragment-id="frag" />'
    '<set-header name="a" exists-action="override"><value>{{Shown Name}}</value></set-header>'
    '<set-backend-service backend-id="@(context.Variables[&quot;b&quot;])" />'
    "</inbound></policies>"
)


def _config(**extra: Any) -> dict[str, Any]:
    config: dict[str, Any] = {
        "allow_anonymous": True,
        "control_plane": {"enabled": True},
        "workload_identity": {"mode": "demo"},
        "backends": {
            "known": {"url": "http://known.test"},
            "pool": {"type": "pool", "pool": [{"backend_id": "known"}]},
        },
        "named_values": {"nv": {"value": "x", "display_name": "Shown Name"}},
        "policy_fragments": {"frag": '<set-backend-service backend-id="pool" />'},
        "api_version_sets": {"v": {"display_name": "V", "versioning_scheme": "Header", "version_header_name": "v"}},
        "products": {"gold": {"name": "Gold", "groups": ["devs"], "tags": ["blue"]}},
        "tags": {"blue": {"display_name": "Blue"}},
        "groups": {"devs": {"id": "devs", "name": "Devs", "users": ["ada"]}},
        "users": {"ada": {"id": "ada", "email": "ada@example.test", "name": "Ada"}},
        "subscription": {
            "subscriptions": {
                "by-product": {
                    "id": "by-product",
                    "name": "by-product",
                    "keys": {"primary": "p1", "secondary": "s1"},
                    "products": ["gold"],
                },
                "by-api": {
                    "id": "by-api",
                    "name": "by-api",
                    "keys": {"primary": "p2", "secondary": "s2"},
                    "api_id": "chat",
                },
            }
        },
        "apis": {
            "chat": {
                "name": "chat",
                "path": "chat",
                "upstream_base_url": "http://upstream.test",
                "backend": "known",
                "products": ["gold"],
                "tags": ["blue"],
                "api_version_set": "v",
                "api_version": "1",
                "policies_xml": POLICY,
                "operations": {
                    "post": {"name": "post", "method": "POST", "url_template": "/x", "tags": ["blue"]},
                },
            }
        },
    }
    config.update(extra)
    return config


def _cfg(**extra: Any) -> GatewayConfig:
    return GatewayConfig.model_validate(_config(**extra))


def _routes_only(**route: Any) -> GatewayConfig:
    return GatewayConfig.model_validate(
        {
            "allow_anonymous": True,
            "backends": {"known": {"url": "http://known.test"}},
            "routes": [{"name": "legacy", "path_prefix": "/legacy", "upstream_base_url": "http://u.test", **route}],
        }
    )


def test_every_kind_of_reference_is_listed_once() -> None:
    found = set(references(_cfg()))

    assert found == {
        Reference("API chat", "backend", "known"),
        Reference("pool pool", "backend", "known"),
        Reference("policy at API chat", "backend", "known"),
        Reference("policy fragment frag", "backend", "pool"),
        Reference("policy at API chat", "policy_fragment", "frag"),
        Reference("policy at API chat", "named_value", "nv"),
        Reference("API chat", "api_version_set", "v"),
        Reference("API chat", "product", "gold"),
        Reference("subscription by-product", "product", "gold"),
        Reference("API chat", "tag", "blue"),
        Reference("operation chat:post", "tag", "blue"),
        Reference("product gold", "tag", "blue"),
        Reference("product gold", "group", "devs"),
        Reference("group devs", "user", "ada"),
        Reference("subscription by-api", "api", "chat"),
    }
    assert len(references(_cfg())) == len(found)


def test_a_complete_config_has_no_missing_references() -> None:
    assert missing_references(_cfg()) == []


def test_referrers_names_every_place_a_resource_is_used() -> None:
    cfg = _cfg()

    assert referrers(cfg, "backend", "known") == ["API chat", "pool pool", "policy at API chat"]
    assert referrers(cfg, "named_value", "nv") == ["policy at API chat"]
    assert referrers(cfg, "policy_fragment", "frag") == ["policy at API chat"]
    assert referrers(cfg, "tag", "blue") == ["API chat", "operation chat:post", "product gold"]
    assert referrers(cfg, "backend", "unused") == []


def test_missing_references_reports_each_absent_target() -> None:
    cfg = _cfg()
    del cfg.backends["pool"]
    del cfg.tags["blue"]

    assert set(missing_references(cfg)) == {
        Reference("policy fragment frag", "backend", "pool"),
        Reference("API chat", "tag", "blue"),
        Reference("operation chat:post", "tag", "blue"),
        Reference("product gold", "tag", "blue"),
    }


def test_materialised_routes_are_not_counted_as_separate_referrers() -> None:
    cfg = _cfg()
    cfg.routes = cfg.materialize_routes()

    assert referrers(cfg, "backend", "known") == ["API chat", "pool pool", "policy at API chat"]


def test_hand_authored_route_backend_is_a_reference() -> None:
    cfg = _routes_only(backend="known")

    assert referrers(cfg, "backend", "known") == ["route legacy"]


def test_hand_authored_route_naming_an_unknown_backend_is_rejected_at_load() -> None:
    with pytest.raises(ValueError, match=r"unknown backend referenced by route legacy: ghost"):
        validate_policy_config(_routes_only(backend="ghost"))


def test_delete_backend_used_only_by_a_hand_authored_route_is_refused() -> None:
    config = _routes_only(backend="known")
    config.control_plane.enabled = True
    with TestClient(create_app(config=config)) as client:
        refused = client.delete("/apim/management/backends/known", headers=HEADERS)
    assert refused.status_code == 400, refused.text
    assert "route legacy" in refused.text


def test_delete_named_value_still_referenced_is_refused_naming_the_policy() -> None:
    with TestClient(create_app(config=_cfg())) as client:
        refused = client.delete("/apim/management/named-values/nv", headers=HEADERS)
        still_there = client.get("/apim/management/named-values/nv", headers=HEADERS)
    assert refused.status_code == 400, refused.text
    assert "/apis/chat;rev=1/policies/policy" in refused.text
    assert still_there.status_code == 200


def test_delete_fragment_still_included_is_refused_listing_the_policy() -> None:
    """A live APIM answers 400 and lists the policies by resource path (observed 2026-12-05)."""
    with TestClient(create_app(config=_cfg())) as client:
        refused = client.delete("/apim/management/policy-fragments/frag", headers=HEADERS)
        still_there = client.get("/apim/management/policy-fragments/frag", headers=HEADERS)
    assert refused.status_code == 400, refused.text
    assert refused.json()["detail"] == (
        "The Policy Fragment 'frag' is used by the following entities:\r\n/apis/chat;rev=1/policies/policy\r\n"
    )
    assert still_there.status_code == 200


def test_delete_version_set_in_use_is_refused() -> None:
    with TestClient(create_app(config=_cfg())) as client:
        refused = client.delete("/apim/management/api-version-sets/v", headers=HEADERS)
    assert refused.status_code == 400, refused.text
    assert refused.json()["detail"] == "VersionSet cannot be deleted since it has existing APIs."


@pytest.mark.parametrize(
    "path",
    [
        "/apim/management/products/gold?deleteSubscriptions=true",
        "/apim/management/tags/blue",
        "/apim/management/groups/devs",
        "/apim/management/users/ada",
        "/apim/management/apis/chat",
        "/apim/management/apis/chat/operations/post",
        "/apim/management/subscriptions/by-api",
    ],
)
def test_no_delete_leaves_a_reference_to_something_missing(path: str) -> None:
    app = create_app(config=_cfg())
    with TestClient(app) as client:
        deleted = client.delete(path, headers=HEADERS)
        assert deleted.status_code == 200, deleted.text
        assert missing_references(app.state.gateway_config) == []


def test_deleting_an_api_releases_the_subscriptions_scoped_to_it() -> None:
    app = create_app(config=_cfg())
    with TestClient(app) as client:
        assert client.delete("/apim/management/apis/chat", headers=HEADERS).status_code == 200
        subscription = app.state.gateway_config.subscription.subscriptions["by-api"]
    assert subscription.api_id is None
    assert subscription.scope is None
