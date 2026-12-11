"""A subscription key sent as `Authorization: Bearer <key>`.

Azure reads it only on an API whose `subscriptionKeyParameterNames.bearer` is
`enabled`, and only after the header and the query parameter:
https://learn.microsoft.com/en-us/azure/api-management/api-management-subscriptions
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from management_auth import OPERATOR

from app.config import (
    ApiConfig,
    GatewayConfig,
    OperationConfig,
    Subscription,
    SubscriptionConfig,
    SubscriptionKeyPair,
)
from app.main import create_app

MISSING = "Access denied due to missing subscription key. Make sure to include subscription key when making requests to an API."
INVALID = "Access denied due to invalid subscription key. Make sure to provide a valid key for an active subscription."


def _client(bearer: str | None, seen: list[httpx.Request] | None = None) -> TestClient:
    api: dict[str, Any] = {
        "name": "models",
        "path": "llm",
        "upstream_base_url": "http://upstream.test",
        "operations": {"chat": OperationConfig(name="chat", method="GET", url_template="/chat")},
    }
    if bearer is not None:
        api["subscription_key_bearer"] = bearer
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
        apis={"models": ApiConfig(**api)},
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        return httpx.Response(200, json={"ok": True})

    return TestClient(create_app(config=config, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler))))


def test_a_bearer_key_is_not_read_unless_the_api_enables_it() -> None:
    for setting in (None, "disabled"):
        with _client(setting) as client:
            resp = client.get("/llm/chat", headers={"Authorization": "Bearer good"})
        assert resp.status_code == 401, setting
        assert resp.json()["message"] == MISSING


def test_an_enabled_api_accepts_the_key_as_a_bearer_value() -> None:
    with _client("enabled") as client:
        assert client.get("/llm/chat", headers={"Authorization": "Bearer good"}).status_code == 200
        assert client.get("/llm/chat", headers={"authorization": "bearer good2"}).status_code == 200


def test_a_wrong_bearer_value_is_an_invalid_key() -> None:
    with _client("enabled") as client:
        resp = client.get("/llm/chat", headers={"Authorization": "Bearer nope"})
    assert resp.status_code == 401
    assert resp.json()["message"] == INVALID


def test_another_authorization_scheme_supplies_no_key() -> None:
    with _client("enabled") as client:
        resp = client.get("/llm/chat", headers={"Authorization": "Basic Z29vZA=="})
    assert resp.status_code == 401
    assert resp.json()["message"] == MISSING


def test_an_invalid_header_key_is_not_retried_with_the_bearer_value() -> None:
    with _client("enabled") as client:
        resp = client.get("/llm/chat", headers={"Ocp-Apim-Subscription-Key": "wrong", "Authorization": "Bearer good"})
    assert resp.status_code == 401
    assert resp.json()["message"] == INVALID


def test_the_header_and_the_query_parameter_come_before_the_bearer_value() -> None:
    with _client("enabled") as client:
        by_header = client.get(
            "/llm/chat", headers={"Ocp-Apim-Subscription-Key": "good", "Authorization": "Bearer some.access.token"}
        )
        by_query = client.get("/llm/chat?subscription-key=good", headers={"Authorization": "Bearer some.access.token"})
        wrong_query = client.get("/llm/chat?subscription-key=wrong", headers={"Authorization": "Bearer good"})
    assert by_header.status_code == 200
    assert by_query.status_code == 200
    assert wrong_query.status_code == 401
    assert wrong_query.json()["message"] == INVALID


def test_the_setting_survives_a_config_round_trip_and_is_left_out_when_unset() -> None:
    api = {"name": "models", "path": "llm", "upstream_base_url": "http://upstream.test"}
    enabled = GatewayConfig(apis={"models": ApiConfig(**api, subscription_key_bearer="enabled")})
    dumped = enabled.model_dump(mode="json")
    assert dumped["apis"]["models"]["subscription_key_bearer"] == "enabled"
    assert GatewayConfig.model_validate(dumped).apis["models"].subscription_key_bearer == "enabled"

    unset = GatewayConfig(apis={"models": ApiConfig(**api)}).model_dump(mode="json")
    assert "subscription_key_bearer" not in unset["apis"]["models"]


def test_authorization_still_reaches_the_backend() -> None:
    """As a live APIM does (2026-12-11, tests/test_live_apim_batch1.py); Azure's docs do not say."""
    seen: list[httpx.Request] = []
    with _client("enabled", seen) as client:
        client.get("/llm/chat", headers={"Authorization": "Bearer good"})
    assert seen[0].headers["authorization"] == "Bearer good"


def test_a_management_save_turns_it_on_for_the_running_gateway(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config_path = tmp_path / "apim.json"
    api = {"name": "models", "path": "llm", "upstream_base_url": "http://upstream.test"}
    config_path.write_text(
        json.dumps(
            {
                "allow_anonymous": True,
                "control_plane": {"enabled": True},
                "subscription": {
                    "required": True,
                    "subscriptions": {
                        "demo": {"id": "sub1", "name": "demo", "keys": {"primary": "good", "secondary": "good2"}}
                    },
                },
                "apis": {
                    "models": {
                        **api,
                        "operations": {"chat": {"name": "chat", "method": "GET", "url_template": "/chat"}},
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("APIM_CONFIG_PATH", str(config_path))
    upstream = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, json={})))

    with TestClient(create_app(http_client=upstream)) as client:
        before = client.get("/llm/chat", headers={"Authorization": "Bearer good"})
        saved = client.put(
            "/apim/management/apis/models", headers=OPERATOR, json={**api, "subscription_key_bearer": "enabled"}
        )
        after = client.get("/llm/chat", headers={"Authorization": "Bearer good"})
        refused = client.put(
            "/apim/management/apis/models", headers=OPERATOR, json={**api, "subscription_key_bearer": "yes"}
        )

    assert before.status_code == 401
    assert saved.status_code == 200, saved.text
    assert saved.json()["subscription_key_bearer"] == "enabled"
    assert after.status_code == 200
    assert refused.status_code in (400, 422)
