from __future__ import annotations

import time

import httpx
import pytest
from fastapi.testclient import TestClient

from app.backend_pool import record_backend_result, select_pool_member
from app.config import (
    BackendCircuitBreakerConfig,
    BackendCodeRange,
    BackendConfig,
    BackendPoolMemberConfig,
    BackendSessionAffinityConfig,
    BackendSessionIdConfig,
    GatewayConfig,
    RouteConfig,
)
from app.main import create_app
from app.urls import http_url


def _pool_config(
    *,
    members: list[BackendPoolMemberConfig],
    circuit_breaker: BackendCircuitBreakerConfig | None = None,
    proxy_max_attempts: int = 1,
) -> GatewayConfig:
    return GatewayConfig(
        allow_anonymous=True,
        proxy_max_attempts=proxy_max_attempts,
        proxy_retry_statuses=[500, 502, 503, 504],
        backends={
            "backend-a": BackendConfig(url=http_url("backend-a")),
            "backend-b": BackendConfig(url=http_url("backend-b")),
            "llm-pool": BackendConfig(type="pool", pool=members, circuit_breaker=circuit_breaker),
        },
        routes=[
            RouteConfig(
                name="r1",
                path_prefix="/api",
                upstream_base_url=http_url("unused"),
                upstream_path_prefix="/api",
                backend="llm-pool",
            )
        ],
    )


def _host_echo_client(config: GatewayConfig, *, failing_hosts: set[str] | None = None) -> TestClient:
    failing = failing_hosts or set()

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.host in failing:
            return httpx.Response(500, text="boom")
        return httpx.Response(200, json={"host": req.url.host})

    app = create_app(config=config, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    return TestClient(app)


@pytest.mark.contract("BACKEND-POOL")
def test_pool_round_robin_alternates_members() -> None:
    config = _pool_config(
        members=[
            BackendPoolMemberConfig(backend_id="backend-a"),
            BackendPoolMemberConfig(backend_id="backend-b"),
        ]
    )
    with _host_echo_client(config) as client:
        hosts = []
        backend_ids = []
        for _ in range(4):
            resp = client.get("/api/health")
            assert resp.status_code == 200
            assert resp.headers["x-apim-backend-pool"] == "llm-pool"
            hosts.append(resp.json()["host"])
            backend_ids.append(resp.headers["x-apim-backend-id"])
    assert hosts == ["backend-a", "backend-b", "backend-a", "backend-b"]
    assert backend_ids == ["backend-a", "backend-b", "backend-a", "backend-b"]


@pytest.mark.contract("BACKEND-POOL")
def test_pool_weights_bias_the_rotation() -> None:
    config = _pool_config(
        members=[
            BackendPoolMemberConfig(backend_id="backend-a", weight=2),
            BackendPoolMemberConfig(backend_id="backend-b", weight=1),
        ]
    )
    with _host_echo_client(config) as client:
        hosts = [client.get("/api/health").json()["host"] for _ in range(6)]
    assert hosts.count("backend-a") == 4
    assert hosts.count("backend-b") == 2


@pytest.mark.contract("BACKEND-POOL")
def test_pool_fails_over_and_opens_circuit() -> None:
    config = _pool_config(
        members=[
            BackendPoolMemberConfig(backend_id="backend-a"),
            BackendPoolMemberConfig(backend_id="backend-b"),
        ],
        circuit_breaker=BackendCircuitBreakerConfig(failure_count=1, trip_duration_seconds=60.0),
        proxy_max_attempts=2,
    )
    with _host_echo_client(config, failing_hosts={"backend-a"}) as client:
        first = client.get("/api/health")
        assert first.status_code == 200
        assert first.json()["host"] == "backend-b"
        assert first.headers["x-apim-backend-id"] == "backend-b"

        # backend-a's circuit is now open, so the rotation sticks to backend-b.
        for _ in range(3):
            resp = client.get("/api/health")
            assert resp.status_code == 200
            assert resp.json()["host"] == "backend-b"


@pytest.mark.contract("BACKEND-POOL")
def test_pool_returns_503_when_all_members_are_open() -> None:
    """A live gateway answers for an exhausted pool with an empty body and when to try again.

    https://learn.microsoft.com/en-us/azure/api-management/backends
    """
    config = _pool_config(
        members=[
            BackendPoolMemberConfig(backend_id="backend-a"),
            BackendPoolMemberConfig(backend_id="backend-b"),
        ],
        circuit_breaker=BackendCircuitBreakerConfig(failure_count=1, trip_duration_seconds=60.0),
        proxy_max_attempts=2,
    )
    with _host_echo_client(config, failing_hosts={"backend-a", "backend-b"}) as client:
        first = client.get("/api/health")
        assert first.status_code == 500

        second = client.get("/api/health")
        assert second.status_code == 503
        assert second.content == b""
        assert second.headers["retry-after"].endswith("GMT")


@pytest.mark.contract("BACKEND-POOL")
def test_pool_member_recovers_after_trip_duration() -> None:
    config = _pool_config(
        members=[BackendPoolMemberConfig(backend_id="backend-a")],
        circuit_breaker=BackendCircuitBreakerConfig(failure_count=1, trip_duration_seconds=0.05),
        proxy_max_attempts=1,
    )
    failing: set[str] = {"backend-a"}
    with _host_echo_client(config, failing_hosts=failing) as client:
        assert client.get("/api/health").status_code == 500
        assert client.get("/api/health").status_code == 503

        failing.clear()
        time.sleep(0.1)
        recovered = client.get("/api/health")
        assert recovered.status_code == 200
        assert recovered.json()["host"] == "backend-a"


@pytest.mark.contract("BACKEND-POOL")
def test_pool_prefers_lower_priority_group() -> None:
    config = _pool_config(
        members=[
            BackendPoolMemberConfig(backend_id="backend-a", priority=1),
            BackendPoolMemberConfig(backend_id="backend-b", priority=2),
        ],
        circuit_breaker=BackendCircuitBreakerConfig(failure_count=1, trip_duration_seconds=60.0),
        proxy_max_attempts=2,
    )
    with _host_echo_client(config) as client:
        hosts = [client.get("/api/health").json()["host"] for _ in range(3)]
    assert hosts == ["backend-a", "backend-a", "backend-a"]

    with _host_echo_client(config, failing_hosts={"backend-a"}) as client:
        resp = client.get("/api/health")
        assert resp.status_code == 200
        assert resp.json()["host"] == "backend-b"


def test_pool_backend_requires_members() -> None:
    with pytest.raises(ValueError):
        BackendConfig(type="pool")
    with pytest.raises(ValueError):
        BackendConfig()


def test_select_pool_member_round_robin_without_fastapi() -> None:
    cfg = _pool_config(
        members=[
            BackendPoolMemberConfig(backend_id="backend-a"),
            BackendPoolMemberConfig(backend_id="backend-b"),
        ]
    )
    health: dict = {}
    pool = cfg.backends["llm-pool"]
    first = select_pool_member(cfg, health, "llm-pool", pool, now=0.0)
    second = select_pool_member(cfg, health, "llm-pool", pool, now=0.0)
    assert first is not None and second is not None
    assert first[0] == "backend-a"
    assert second[0] == "backend-b"


def test_record_backend_result_trips_open_circuit() -> None:
    breaker = BackendCircuitBreakerConfig(failure_count=1, interval_seconds=60.0, trip_duration_seconds=30.0)
    health: dict = {}
    record_backend_result(health, breaker, "backend-a", now=10.0, failed=True)
    assert health["backend-a"]["open_until"] == 40.0


def test_retry_status_that_is_not_a_breaker_failure_retries_same_member() -> None:
    """Retry selection must not trip a breaker outside its failure condition.

    https://learn.microsoft.com/en-us/azure/api-management/backends
    """
    config = _pool_config(
        members=[
            BackendPoolMemberConfig(backend_id="backend-a"),
            BackendPoolMemberConfig(backend_id="backend-b"),
        ],
        circuit_breaker=BackendCircuitBreakerConfig(
            failure_count=1,
            status_code_ranges=[BackendCodeRange(min=500, max=500)],
        ),
        proxy_max_attempts=2,
    )
    calls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req.url.host)
        return httpx.Response(503, text="retry")

    app = create_app(config=config, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    with TestClient(app) as client:
        response = client.get("/api/health")

    assert response.status_code == 503
    assert calls == ["backend-a", "backend-a"]


def test_circuit_breaker_accepts_retry_after_duration() -> None:
    """acceptRetryAfter uses the backend Retry-After duration when tripping.

    https://learn.microsoft.com/en-us/azure/api-management/backends
    """
    config = _pool_config(
        members=[BackendPoolMemberConfig(backend_id="backend-a")],
        circuit_breaker=BackendCircuitBreakerConfig(
            failure_count=1,
            trip_duration_seconds=30,
            accept_retry_after=True,
        ),
        proxy_max_attempts=1,
    )

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(503, headers={"Retry-After": "120"}, text="retry")

    app = create_app(config=config, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    with TestClient(app) as client:
        assert client.get("/api/health").status_code == 503

    assert app.state.backend_health["backend-a"]["open_until"] - time.time() > 100


def test_pool_session_affinity_sets_cookie_and_reuses_member() -> None:
    """APIM pool session awareness routes later cookie-bearing calls alike.

    https://learn.microsoft.com/en-us/azure/api-management/backends
    """
    config = _pool_config(
        members=[
            BackendPoolMemberConfig(backend_id="backend-a"),
            BackendPoolMemberConfig(backend_id="backend-b"),
        ]
    )
    config.backends["llm-pool"].session_affinity = BackendSessionAffinityConfig(
        session_id=BackendSessionIdConfig(source="Cookie", name="SessionId")
    )

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"host": req.url.host})

    app = create_app(config=config, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    with TestClient(app, base_url="https://testserver") as client:  # the cookie is Secure
        first = client.get("/api/health")
        second = client.get("/api/health")

    assert first.status_code == second.status_code == 200
    assert first.json() == second.json() == {"host": "backend-a"}
    assert first.headers["set-cookie"].startswith("SessionId=YmFja2VuZC1h;")
