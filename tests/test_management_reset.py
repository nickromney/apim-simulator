"""POST /apim/management/reset: back to the start-of-process config with empty runtime state."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from management_auth import OPERATOR, bearer

from app.config import (
    ApiConfig,
    BackendCircuitBreakerConfig,
    BackendConfig,
    BackendPoolMemberConfig,
    GatewayConfig,
    OperationConfig,
    RouteConfig,
)
from app.control_plane import ControlPlaneConfig
from app.main import create_app
from app.management_service import ManagementService
from app.runtime_reset import KEPT
from app.urls import http_url

RESET = "/apim/management/reset"
FAULTS = "/apim/management/faults"
LIMITED = (
    '<policies><inbound><rate-limit calls="2" renewal-period="300" /></inbound>'
    "<backend><forward-request /></backend><outbound /><on-error /></policies>"
)


def _config() -> GatewayConfig:
    return GatewayConfig(
        allow_anonymous=True,
        control_plane=ControlPlaneConfig(enabled=True),
        trace_enabled=True,
        trace_allow_unauthenticated=True,
        proxy_retry_statuses=[503],
        backends={
            "backend-a": BackendConfig(url=http_url("backend-a")),
            "pool": BackendConfig(
                type="pool",
                pool=[BackendPoolMemberConfig(backend_id="backend-a")],
                circuit_breaker=BackendCircuitBreakerConfig(failure_count=1, trip_duration_seconds=600.0),
            ),
        },
        routes=[
            RouteConfig(
                name="limited",
                path_prefix="/limited",
                upstream_base_url=http_url("upstream"),
                upstream_path_prefix="/limited",
                policies_xml=LIMITED,
            ),
            RouteConfig(
                name="pooled",
                path_prefix="/pooled",
                upstream_base_url=http_url("unused"),
                upstream_path_prefix="/pooled",
                backend="pool",
            ),
        ],
    )


def _client(config: GatewayConfig | None = None) -> TestClient:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"host": request.url.host})

    transport = httpx.MockTransport(handler)
    return TestClient(create_app(config=config or _config(), http_client=httpx.AsyncClient(transport=transport)))


@pytest.mark.contract("MGMT-RESET")
def test_reset_restores_a_management_write_and_clears_runtime_state() -> None:
    with _client() as client:
        # A management write, a spent rate limit, a trace, an open circuit and a fault rule.
        added = client.put(
            "/apim/management/backends/extra", headers=OPERATOR, json={"url": "http://extra.example.test"}
        )
        limited = [client.get("/limited/x", headers={"x-apim-trace": "true"}) for _ in range(3)]
        trace_id = limited[0].headers["x-apim-trace-id"]
        client.put(
            FAULTS,
            headers=OPERATOR,
            json={"seed": 1, "rules": [{"name": "down", "times": 1, "fault": {"type": "status", "status": 503}}]},
        )
        tripped = [client.get("/pooled/x").status_code for _ in range(2)]

        reset = client.post(RESET, headers=OPERATOR)

        backends = {item["id"] for item in client.get("/apim/management/backends", headers=OPERATOR).json()}
        after_limited = [client.get("/limited/x").status_code for _ in range(2)]
        after_pooled = client.get("/pooled/x").status_code
        old_trace = client.get(f"/apim/trace/{trace_id}").status_code
        traces = client.get("/apim/management/traces", headers=OPERATOR).json()["items"]
        faults = client.get(FAULTS, headers=OPERATOR).json()
        activity = client.get("/apim/management/monitoring/activity-logs", headers=OPERATOR).json()["items"]
        second = client.post(RESET, headers=OPERATOR)

    assert added.status_code == 200
    assert [resp.status_code for resp in limited] == [200, 200, 429]
    # The injected 503 opened backend-a's circuit, so the pool had nothing left to offer.
    assert tripped == [503, 503]

    assert reset.status_code == 200
    assert reset.json() == {
        "status": "reset",
        "config": {
            "baseline": "process_start",
            "persisted": False,
            "apis": 0,
            "routes": 2,
            "products": 0,
            "subscriptions": 0,
            "backends": 2,
        },
        "cleared": {
            "traces": 3,
            "monitoring_records": 7,
            "cache_entries": 2,
            "rate_limit_counters": 1,
            "quota_counters": 0,
            "backend_health_entries": 2,
            "notifications": 0,
            "fault_rules": 1,
        },
        "kept": list(KEPT),
    }
    assert backends == {"backend-a", "pool"}
    assert after_limited == [200, 200]
    assert after_pooled == 200
    assert old_trace == 404
    assert traces == []
    assert faults == {"seed": None, "rules": []}
    # The reset call itself is the first thing the fresh activity log records.
    assert [item["path"] for item in activity] == [RESET]
    assert second.status_code == 200
    assert second.json()["cleared"]["fault_rules"] == 0
    assert second.json()["config"] == reset.json()["config"]


@pytest.mark.contract("MGMT-RESET")
def test_reset_rewrites_the_config_file_so_a_reload_keeps_the_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path = tmp_path / "apim.json"
    config_path.write_text(json.dumps(_config().model_dump(mode="json")), encoding="utf-8")
    monkeypatch.setenv("APIM_CONFIG_PATH", str(config_path))

    # No config argument: the app reads the file, as the server process does at start.
    with TestClient(create_app()) as client:
        client.put("/apim/management/backends/extra", headers=OPERATOR, json={"url": "http://extra.example.test"})
        written = json.loads(config_path.read_text(encoding="utf-8"))
        reset = client.post(RESET, headers=OPERATOR)
        restored = json.loads(config_path.read_text(encoding="utf-8"))
        reloaded = client.post("/apim/reload", headers=OPERATOR)
        backends = {item["id"] for item in client.get("/apim/management/backends", headers=OPERATOR).json()}

    assert "extra" in written["backends"]
    assert reset.status_code == 200
    assert reset.json()["config"]["persisted"] is True
    assert set(restored["backends"]) == {"backend-a", "pool"}
    assert reloaded.status_code == 200
    assert backends == {"backend-a", "pool"}


def test_reset_returns_to_process_start_not_to_a_later_reload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config_path = tmp_path / "apim.json"
    config_path.write_text(json.dumps(_config().model_dump(mode="json")), encoding="utf-8")
    monkeypatch.setenv("APIM_CONFIG_PATH", str(config_path))

    with TestClient(create_app()) as client:
        edited = _config()
        edited.backends["hand-edit"] = BackendConfig(url="http://hand-edit.example.test")
        config_path.write_text(json.dumps(edited.model_dump(mode="json")), encoding="utf-8")
        client.post("/apim/reload", headers=OPERATOR)
        before = {item["id"] for item in client.get("/apim/management/backends", headers=OPERATOR).json()}
        client.post(RESET, headers=OPERATOR)
        after = {item["id"] for item in client.get("/apim/management/backends", headers=OPERATOR).json()}

    assert "hand-edit" in before
    assert after == {"backend-a", "pool"}
    assert "hand-edit" not in json.loads(config_path.read_text(encoding="utf-8"))["backends"]


def test_debug_credentials_survive_a_reset() -> None:
    config = GatewayConfig(
        allow_anonymous=True,
        control_plane=ControlPlaneConfig(enabled=True),
        apis={
            "orders": ApiConfig(
                subscription_required=False,
                name="orders",
                path="orders",
                upstream_base_url=http_url("orders"),
                operations={"get": OperationConfig(name="get", method="GET", url_template="/{id}")},
            )
        },
    )
    with _client(config) as client:
        minted = client.post(
            "/apim/management/gateways/managed/listDebugCredentials", headers=OPERATOR, json={"apiId": "orders"}
        )
        client.post(RESET, headers=OPERATOR)
        traced = client.get("/orders/1", headers={"Apim-Debug-Authorization": minted.json()["token"]})

    assert traced.status_code == 200
    assert "apim-trace-id" in traced.headers


def test_reset_honours_delete_locks_and_then_clears_nothing() -> None:
    with _client() as client:
        client.put("/apim/management/backends/extra", headers=OPERATOR, json={"url": "http://extra.example.test"})
        locked = client.put(
            "/apim/management/security/governance", headers=OPERATOR, json={"delete_locks": {"backends": ["extra"]}}
        )
        client.put(FAULTS, headers=OPERATOR, json={"seed": None, "rules": [{"name": "slow", "latency_ms": 0}]})
        reset = client.post(RESET, headers=OPERATOR)
        rules = client.get(FAULTS, headers=OPERATOR).json()["rules"]

    assert locked.status_code == 200
    assert reset.status_code == 409
    assert [rule["name"] for rule in rules] == ["slow"]


@pytest.mark.contract("MGMT-RESET")
def test_reset_requires_a_service_wide_write_token() -> None:
    with _client() as client:
        statuses = [
            client.post(RESET).status_code,
            client.post(RESET, headers=bearer(roles=["reader"])).status_code,
            client.post(RESET, headers=bearer(roles=["operator"])).status_code,
            client.post(
                RESET, headers=bearer(apim_grants=[{"role": "contributor", "api_ids": ["orders"]}])
            ).status_code,
            client.post(RESET, headers=OPERATOR).status_code,
        ]

    assert statuses == [401, 403, 403, 403, 200]


def test_reset_is_hidden_when_the_management_plane_is_off() -> None:
    config = _config()
    config.control_plane = ControlPlaneConfig(enabled=False)
    with _client(config) as client:
        assert client.post(RESET, headers=OPERATOR).status_code == 404


def test_reset_without_a_recorded_baseline_is_refused() -> None:
    service = ManagementService(
        app=SimpleNamespace(state=SimpleNamespace(gateway_config=GatewayConfig())),
        serialize_gateway_config=lambda current: "",
        build_oidc_verifiers=lambda current: {},
    )
    with pytest.raises(HTTPException) as refused:
        service.reset_to_baseline()

    assert refused.value.status_code == 500
    assert refused.value.detail == "Reset not available"


def test_the_baseline_is_a_private_copy() -> None:
    config = _config()
    with _client(config) as client:
        # Mutating the object the app was built from must not move the baseline.
        config.backends["late"] = BackendConfig(url="http://late.example.test")
        client.post(RESET, headers=OPERATOR)
        backends = {item["id"] for item in client.get("/apim/management/backends", headers=OPERATOR).json()}

    assert backends == {"backend-a", "pool"}
