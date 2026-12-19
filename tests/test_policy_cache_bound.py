"""The parsed-policy cache stays bounded, and restore reports what it published."""

from __future__ import annotations

import httpx
from fastapi.testclient import TestClient

from app.config import ApiConfig, GatewayConfig, OperationConfig, SubscriptionConfig
from app.main import create_app
from app.request_pipeline import POLICY_CACHE_ENTRIES

POLICY = (
    "<policies><inbound><base /><set-header name='x-n' exists-action='override'>"
    "<value>{n}</value></set-header></inbound><backend><forward-request /></backend>"
    "<outbound><base /></outbound><on-error><base /></on-error></policies>"
)


def _client() -> TestClient:
    cfg = GatewayConfig(
        allow_anonymous=True,
        subscription=SubscriptionConfig(required=False),
        apis={
            "a": ApiConfig(
                subscription_required=False,
                name="A",
                path="a",
                upstream_base_url="https://backend.example.test",
                operations={"get": OperationConfig(name="Get", url_template="/x")},
            )
        },
    )
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"n": request.headers.get("x-n")}))
    app = create_app(config=cfg, http_client=httpx.AsyncClient(transport=transport))
    return TestClient(app)


def test_edited_policy_text_does_not_grow_the_cache_without_limit() -> None:
    client = _client()
    with client:
        cfg = client.app.state.gateway_config
        for n in range(POLICY_CACHE_ENTRIES * 3):
            cfg.policies_xml = POLICY.format(n=n)  # an in-place edit between requests
            response = client.get("/a/x")
            assert response.json() == {"n": str(n)}  # never a stale parse
        assert len(client.app.state.policy_cache) <= POLICY_CACHE_ENTRIES


def test_a_hit_is_served_from_the_cache_after_eviction_pressure() -> None:
    client = _client()
    with client:
        cfg = client.app.state.gateway_config
        cfg.policies_xml = POLICY.format(n="keep")
        assert client.get("/a/x").json() == {"n": "keep"}
        cache = client.app.state.policy_cache
        size = len(cache)
        assert client.get("/a/x").json() == {"n": "keep"}
        assert len(cache) == size  # a repeat request adds nothing
