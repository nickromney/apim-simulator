"""Backend fault and latency injection through /apim/management/faults."""

from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient
from management_auth import OPERATOR, bearer

import app.fault_injection as fault_injection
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
from app.fault_injection import FaultRuleSet, FaultStore
from app.main import create_app
from app.urls import http_url

FAULTS = "/apim/management/faults"
RATE_LIMITED = {"type": "status", "status": 429, "retry_after_seconds": 7, "body": '{"error":"slow down"}'}


_GET_ONE = OperationConfig(name="get", method="GET", url_template="/{id}")


def _config(**overrides) -> GatewayConfig:
    settings = {
        "allow_anonymous": True,
        "control_plane": ControlPlaneConfig(enabled=True),
        "trace_enabled": True,
        "trace_allow_unauthenticated": True,
        "routes": [
            RouteConfig(
                name="r1", path_prefix="/api", upstream_base_url=http_url("upstream"), upstream_path_prefix="/api"
            )
        ],
    }
    return GatewayConfig(**{**settings, **overrides})


def _client(config: GatewayConfig | None = None, calls: list[str] | None = None) -> TestClient:
    def handler(request: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append(request.url.host)
        return httpx.Response(200, json={"host": request.url.host})

    app = create_app(config=config or _config(), http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    return TestClient(app)


def _put(client: TestClient, *rules: dict, seed: int | None = None) -> httpx.Response:
    return client.put(FAULTS, headers=OPERATOR, json={"seed": seed, "rules": list(rules)})


def _fired(client: TestClient) -> dict[str, int]:
    return {rule["name"]: rule["fired"] for rule in client.get(FAULTS, headers=OPERATOR).json()["rules"]}


@pytest.mark.contract("MGMT-FAULT-INJECTION")
def test_status_fault_reaches_the_client_as_a_backend_429_with_retry_after() -> None:
    calls: list[str] = []
    with _client(calls=calls) as client:
        assert _put(client, {"name": "throttle", "fault": RATE_LIMITED}).status_code == 200
        resp = client.get("/api/items", headers={"x-apim-trace": "true"})
        trace = client.get(f"/apim/trace/{resp.headers['x-apim-trace-id']}").json()

    assert resp.status_code == 429
    assert resp.headers["retry-after"] == "7"
    # The body is the backend's, not the gateway's {"statusCode","message"} envelope.
    assert resp.json() == {"error": "slow down"}
    assert calls == []
    assert trace["status"] == 429
    assert trace["injected_faults"] == [
        {"attempt": 1, "backend_id": None, "rules": ["throttle"], "latency_ms": 0, "fault": "status", "status": 429}
    ]


def test_normal_traffic_and_its_trace_are_unchanged_without_rules() -> None:
    with _client() as client:
        resp = client.get("/api/items", headers={"x-apim-trace": "true"})
        trace = client.get(f"/apim/trace/{resp.headers['x-apim-trace-id']}").json()
        described = client.get(FAULTS, headers=OPERATOR)

    assert resp.status_code == 200
    assert "injected_faults" not in trace
    assert described.json() == {"seed": None, "rules": []}


def test_status_fault_is_visible_to_outbound_policy_as_the_backend_response() -> None:
    policy = (
        "<policies><inbound><base /></inbound><backend><forward-request /></backend><outbound><base />"
        '<set-header name="x-seen-status" exists-action="override">'
        "<value>@(context.Response.StatusCode.ToString())</value></set-header>"
        "</outbound><on-error><base /></on-error></policies>"
    )
    with _client(_config(policies_xml=policy)) as client:
        _put(client, {"name": "broken", "fault": {"type": "status", "status": 503, "body": "down"}})
        resp = client.get("/api/items")

    assert resp.status_code == 503
    assert resp.text == "down"
    assert resp.headers["content-type"].startswith("text/plain")
    assert resp.headers["x-seen-status"] == "503"


@pytest.mark.contract("MGMT-FAULT-INJECTION")
def test_times_stops_a_rule_firing() -> None:
    calls: list[str] = []
    with _client(calls=calls) as client:
        _put(client, {"name": "twice", "times": 2, "fault": {"type": "status", "status": 500}})
        statuses = [client.get("/api/items").status_code for _ in range(4)]
        fired = _fired(client)

    assert statuses == [500, 500, 200, 200]
    assert fired == {"twice": 2}
    assert len(calls) == 2


def _statuses_for_seed(seed: int | None, requests: int = 40) -> list[int]:
    with _client() as client:
        _put(client, {"name": "flaky", "probability": 0.5, "fault": {"type": "status", "status": 502}}, seed=seed)
        return [client.get("/api/items").status_code for _ in range(requests)]


@pytest.mark.contract("MGMT-FAULT-INJECTION")
def test_probability_with_a_fixed_seed_is_reproducible() -> None:
    first = _statuses_for_seed(1234)

    assert first == _statuses_for_seed(1234)
    assert {200, 502} == set(first)
    assert first != _statuses_for_seed(4321)


def test_probability_bounds_always_or_never_fire() -> None:
    with _client() as client:
        _put(
            client,
            {"name": "never", "probability": 0, "fault": {"type": "status", "status": 500}},
            {"name": "always", "probability": 1, "fault": {"type": "status", "status": 418}},
        )
        statuses = {client.get("/api/items").status_code for _ in range(5)}
        fired = _fired(client)

    assert statuses == {418}
    assert fired == {"never": 0, "always": 5}


def test_an_unseeded_store_still_decides_probability() -> None:
    store = FaultStore()
    store.replace(
        FaultRuleSet.model_validate(
            {"rules": [{"name": "flaky", "probability": 0.5, "fault": {"type": "connection_error"}}]}
        )
    )
    outcomes = {store.plan(backend_ids=("",), api_id=None) is None for _ in range(200)}

    assert outcomes == {True, False}


def test_first_firing_fault_wins_and_latency_only_rules_add_up(monkeypatch: pytest.MonkeyPatch) -> None:
    sleeps: list[float] = []

    async def record(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(fault_injection, "_sleep", record)
    with _client() as client:
        _put(
            client,
            {"name": "slow", "latency_ms": 250},
            {"name": "first", "latency_ms": 50, "fault": {"type": "status", "status": 500}},
            {"name": "second", "fault": {"type": "status", "status": 503}},
        )
        resp = client.get("/api/items", headers={"x-apim-trace": "true"})
        trace = client.get(f"/apim/trace/{resp.headers['x-apim-trace-id']}").json()
        fired = _fired(client)

    assert resp.status_code == 500
    assert sleeps == [0.3]
    assert fired == {"slow": 1, "first": 1, "second": 0}
    assert trace["injected_faults"][0]["rules"] == ["slow", "first"]


def test_latency_alone_delays_then_calls_the_real_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    sleeps: list[float] = []

    async def record(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(fault_injection, "_sleep", record)
    calls: list[str] = []
    with _client(calls=calls) as client:
        _put(client, {"name": "slow", "latency_ms": 120})
        resp = client.get("/api/items", headers={"x-apim-trace": "true"})
        trace = client.get(f"/apim/trace/{resp.headers['x-apim-trace-id']}").json()

    assert resp.status_code == 200
    assert calls == ["upstream"]
    assert sleeps == [0.12]
    assert trace["injected_faults"] == [
        {"attempt": 1, "backend_id": None, "rules": ["slow"], "latency_ms": 120, "fault": None}
    ]


def test_the_real_sleep_is_awaited() -> None:
    with _client() as client:
        _put(client, {"name": "slow", "latency_ms": 1})
        assert client.get("/api/items").status_code == 200


def test_latency_beyond_the_forward_timeout_is_a_backend_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    sleeps: list[float] = []

    async def record(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(fault_injection, "_sleep", record)
    calls: list[str] = []
    with _client(calls=calls) as client:
        # forward-request waits 300 seconds by default, as APIM does.
        _put(client, {"name": "glacial", "latency_ms": 300_000})
        resp = client.get("/api/items")

    assert resp.status_code == 500
    assert resp.json()["message"] == "Internal server error"
    assert sleeps == [300.0]
    assert calls == []


def _unreachable_upstream_response() -> httpx.Response:
    """What the gateway answers when the backend really cannot be reached."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    app = create_app(config=_config(), http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    with TestClient(app) as client:
        return client.get("/api/items")


@pytest.mark.contract("MGMT-FAULT-INJECTION")
@pytest.mark.parametrize("fault_type", ["connection_error", "timeout"])
def test_transport_faults_answer_as_an_unreachable_backend_does(fault_type: str) -> None:
    genuine = _unreachable_upstream_response()
    calls: list[str] = []
    with _client(calls=calls) as client:
        _put(client, {"name": "down", "fault": {"type": fault_type}})
        resp = client.get("/api/items", headers={"x-apim-trace": "true"})
        trace = client.get(f"/apim/trace/{resp.headers['x-apim-trace-id']}").json()

    assert (resp.status_code, resp.json()["statusCode"], resp.json()["message"]) == (
        genuine.status_code,
        genuine.json()["statusCode"],
        genuine.json()["message"],
    )
    assert resp.status_code == 500
    assert calls == []
    assert trace["reason"] == "backend_connection_failure"
    assert trace["injected_faults"][0]["fault"] == fault_type


def test_connection_error_reaches_on_error_as_a_backend_connection_failure() -> None:
    policy = (
        "<policies><inbound><base /></inbound><backend><forward-request /></backend><outbound><base /></outbound>"
        '<on-error><return-response><set-status code="599" />'
        "<set-body>@(context.LastError.Reason)</set-body></return-response></on-error></policies>"
    )
    with _client(_config(policies_xml=policy)) as client:
        _put(client, {"name": "down", "fault": {"type": "connection_error"}})
        resp = client.get("/api/items")

    assert resp.status_code == 599
    assert resp.text == "BackendConnectionFailure"


@pytest.mark.contract("MGMT-FAULT-INJECTION")
def test_fault_drives_gateway_retry_and_opens_the_pool_circuit_breaker() -> None:
    config = _config(
        proxy_max_attempts=2,
        proxy_retry_statuses=[500, 502, 503, 504],
        backends={
            "backend-a": BackendConfig(url=http_url("backend-a")),
            "backend-b": BackendConfig(url=http_url("backend-b")),
            "pool": BackendConfig(
                type="pool",
                pool=[BackendPoolMemberConfig(backend_id="backend-a"), BackendPoolMemberConfig(backend_id="backend-b")],
                circuit_breaker=BackendCircuitBreakerConfig(failure_count=1, trip_duration_seconds=60.0),
            ),
        },
        routes=[
            RouteConfig(
                name="r1",
                path_prefix="/api",
                upstream_base_url=http_url("unused"),
                upstream_path_prefix="/api",
                backend="pool",
            )
        ],
    )
    calls: list[str] = []
    with _client(config, calls=calls) as client:
        _put(client, {"name": "a-down", "backend": "backend-a", "fault": {"type": "status", "status": 503}})
        first = client.get("/api/health", headers={"x-apim-trace": "true"})
        trace = client.get(f"/apim/trace/{first.headers['x-apim-trace-id']}").json()
        later = [client.get("/api/health") for _ in range(3)]
        fired = _fired(client)

    # The injected 503 was retried, tripped backend-a's breaker and failed over to backend-b.
    assert first.status_code == 200
    assert first.json() == {"host": "backend-b"}
    assert trace["attempts"] == 2
    assert trace["injected_faults"][0]["backend_id"] == "backend-a"
    # With the circuit open the pool never offers backend-a, so the rule has nothing to hit.
    assert [resp.json()["host"] for resp in later] == ["backend-b"] * 3
    assert fired == {"a-down": 1}
    assert calls == ["backend-b"] * 4


def test_a_rule_naming_the_pool_hits_every_member() -> None:
    config = _config(
        backends={
            "backend-a": BackendConfig(url=http_url("backend-a")),
            "pool": BackendConfig(type="pool", pool=[BackendPoolMemberConfig(backend_id="backend-a")]),
        },
        routes=[
            RouteConfig(
                name="r1",
                path_prefix="/api",
                upstream_base_url=http_url("unused"),
                upstream_path_prefix="/api",
                backend="pool",
            )
        ],
    )
    with _client(config) as client:
        _put(client, {"name": "pool-down", "backend": "pool", "fault": {"type": "status", "status": 502}})
        assert client.get("/api/health").status_code == 502


def test_retry_policy_recovers_from_an_injected_429() -> None:
    policy = """\
<policies>
  <inbound><base /></inbound>
  <backend>
    <retry condition="@(context.Response != null &amp;&amp; context.Response.StatusCode == 429)"
           count="2" interval="0">
      <forward-request />
    </retry>
  </backend>
  <outbound><base /></outbound>
  <on-error><base /></on-error>
</policies>
"""
    calls: list[str] = []
    with _client(_config(policies_xml=policy), calls=calls) as client:
        _put(client, {"name": "once", "times": 1, "fault": RATE_LIMITED})
        resp = client.get("/api/items", headers={"x-apim-trace": "true"})
        trace = client.get(f"/apim/trace/{resp.headers['x-apim-trace-id']}").json()

    assert resp.status_code == 200
    assert calls == ["upstream"]
    assert [step["attempt"] for step in trace["policy_steps"] if step["step"] == "retry"] == [0, 1]
    assert len(trace["injected_faults"]) == 1


def test_selectors_limit_a_rule_to_one_api_or_backend() -> None:
    config = _config(
        routes=[],
        backends={"orders-backend": BackendConfig(url=http_url("orders"))},
        apis={
            "orders": ApiConfig(
                name="orders",
                path="orders",
                upstream_base_url=http_url("orders"),
                backend="orders-backend",
                subscription_required=False,
                operations={"get": _GET_ONE},
            ),
            "stock": ApiConfig(
                name="stock",
                path="stock",
                upstream_base_url=http_url("stock"),
                subscription_required=False,
                operations={"get": _GET_ONE},
            ),
        },
    )
    with _client(config) as client:
        _put(client, {"name": "orders-only", "api": "orders", "fault": {"type": "status", "status": 500}})
        by_api = (client.get("/orders/1").status_code, client.get("/stock/1").status_code)
        _put(client, {"name": "backend-only", "backend": "orders-backend", "fault": {"type": "status", "status": 502}})
        by_backend = (client.get("/orders/1").status_code, client.get("/stock/1").status_code)
        _put(client, {"name": "typo", "backend": "no-such-backend", "fault": {"type": "status", "status": 500}})
        unmatched = (client.get("/orders/1").status_code, _fired(client))

    assert by_api == (500, 200)
    assert by_backend == (502, 200)
    assert unmatched == (200, {"typo": 0})


@pytest.mark.contract("MGMT-FAULT-INJECTION")
def test_put_replaces_the_rule_set_and_delete_clears_it() -> None:
    with _client() as client:
        first = _put(client, {"name": "one", "latency_ms": 0}, seed=7)
        client.get("/api/items")
        described = client.get(FAULTS, headers=OPERATOR).json()
        # What GET returned, `fired` included, can be sent straight back.
        replaced = client.put(FAULTS, headers=OPERATOR, json=described)
        second = _put(client, {"name": "two", "fault": {"type": "timeout"}})
        deleted = client.delete(FAULTS, headers=OPERATOR)
        after = client.get(FAULTS, headers=OPERATOR).json()
        resp = client.get("/api/items")

    assert first.json() == {
        "seed": 7,
        "rules": [
            {
                "name": "one",
                "backend": None,
                "api": None,
                "probability": 1.0,
                "times": None,
                "latency_ms": 0,
                "fault": None,
                "fired": 0,
            }
        ],
    }
    assert described["rules"][0]["fired"] == 1
    assert replaced.status_code == 200
    assert replaced.json()["rules"][0]["fired"] == 0
    assert [rule["name"] for rule in second.json()["rules"]] == ["two"]
    assert second.json()["seed"] is None
    assert deleted.status_code == 200
    assert deleted.json() == {"deleted": True, "rules": 1}
    assert after == {"seed": None, "rules": []}
    assert resp.status_code == 200


@pytest.mark.parametrize(
    "body",
    [
        {"rules": [{"name": "x"}]},
        {"rules": [{"name": "x", "latency_ms": 1, "surprise": True}]},
        {"rules": [{"name": "x", "latency_ms": 1}], "surprise": True},
        {"rules": [{"name": "x", "latency_ms": -1}]},
        {"rules": [{"name": "x", "latency_ms": "10"}]},
        {"rules": [{"name": "x", "latency_ms": 1, "probability": 1.5}]},
        {"rules": [{"name": "x", "latency_ms": 1, "times": 0}]},
        {"rules": [{"name": "", "latency_ms": 1}]},
        {"rules": [{"name": "x", "latency_ms": 1}, {"name": "x", "latency_ms": 2}]},
        {"rules": [{"name": "x", "fault": {"type": "status", "status": 200}}]},
        {"rules": [{"name": "x", "fault": {"type": "status"}}]},
        {"rules": [{"name": "x", "fault": {"type": "status", "status": 500, "extra": 1}}]},
        {"rules": [{"name": "x", "fault": {"type": "connection_error", "status": 500}}]},
        {"rules": [{"name": "x", "fault": {"type": "explode"}}]},
        {"seed": "abc", "rules": []},
        {"seed": 1},
        [],
    ],
)
def test_invalid_rule_sets_are_rejected_and_leave_the_rules_alone(body) -> None:
    with _client() as client:
        _put(client, {"name": "kept", "latency_ms": 0})
        resp = client.put(FAULTS, headers=OPERATOR, json=body)
        kept = _fired(client)

    assert resp.status_code == 422
    assert isinstance(resp.json()["detail"], list)
    assert kept == {"kept": 0}


@pytest.mark.contract("MGMT-FAULT-INJECTION")
def test_faults_require_a_management_token_with_the_right_permission() -> None:
    body = {"seed": None, "rules": []}
    reader = bearer(roles=["reader"])
    operator = bearer(roles=["operator"])
    scoped = bearer(apim_grants=[{"role": "contributor", "api_ids": ["orders"]}])
    with _client() as client:
        anonymous = [client.get(FAULTS), client.put(FAULTS, json=body), client.delete(FAULTS)]
        as_reader = [
            client.get(FAULTS, headers=reader),
            client.put(FAULTS, headers=reader, json=body),
            client.delete(FAULTS, headers=reader),
        ]
        as_operator = [client.put(FAULTS, headers=operator, json=body), client.delete(FAULTS, headers=operator)]
        as_scoped = [client.get(FAULTS, headers=scoped), client.put(FAULTS, headers=scoped, json=body)]

    assert [resp.status_code for resp in anonymous] == [401, 401, 401]
    assert [resp.status_code for resp in as_reader] == [200, 403, 403]
    assert [resp.status_code for resp in as_operator] == [200, 200]
    assert [resp.status_code for resp in as_scoped] == [403, 403]


def test_faults_are_hidden_when_the_management_plane_is_off() -> None:
    with _client(_config(control_plane=ControlPlaneConfig(enabled=False))) as client:
        assert client.get(FAULTS, headers=OPERATOR).status_code == 404


@pytest.mark.contract("MGMT-FAULT-INJECTION")
def test_status_fault_reaches_the_client_when_the_gateway_streams_responses() -> None:
    calls: list[str] = []
    with _client(_config(proxy_streaming=True), calls=calls) as client:
        assert client.get("/api/items").status_code == 200
        assert _put(client, {"name": "throttle", "times": 1, "fault": RATE_LIMITED}).status_code == 200
        resp = client.get("/api/items")
        after = client.get("/api/items")

    assert resp.status_code == 429
    assert resp.headers["retry-after"] == "7"
    assert resp.json() == {"error": "slow down"}
    assert after.status_code == 200
    assert calls == ["upstream", "upstream"]
