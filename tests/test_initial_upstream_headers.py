"""`_initial_upstream_headers` skips build_upstream_headers when it could add nothing; the map must not change.

`_reference` is the function as it was, merging build_upstream_headers'
result for every request. Seeded random header lists go through the real
sanitize_forwarding first, under trusted and untrusted peers and with
simulated forwarding on and off, so the scope's headers differ from those
received exactly as they do in the gateway.
"""

from __future__ import annotations

import random
from types import SimpleNamespace

import pytest
from starlette.requests import Request

from app.config import GatewayConfig
from app.network_security import sanitize_forwarding
from app.policy_model import MultiValueMap
from app.proxy import INTERNAL_UPSTREAM_HEADERS, build_upstream_headers
from app.request_pipeline import _NOT_FORWARDED, _forwarded_header_value, _initial_upstream_headers
from app.security import AuthContext

NAMES = [
    b"accept",
    b"cookie",
    b"x-forwarded-for",
    b"x-forwarded-host",
    b"forwarded",
    b"connection",
    b"keep-alive",
    b"te",
    b"host",
    b"content-length",
    b"x-apim-user-email",
    b"x-apim-products",
    b"x-client-cert-thumbprint",
    b"x-hop",
    b"X-Mixed",
    b"\xc0-latin",
    b"x-correlation-id",
]
VALUES = [b"a", b"a, b", b"", b"203.0.113.9", b"keep-alive, x-hop", b"caf\xe9", b"10.0.0.1, 127.0.0.1"]


def _reference(request, auth, cfg, correlation_id) -> MultiValueMap:
    received = request.scope.get("apim.received_headers", request.scope.get("headers", []))
    grouped: dict[str, list[str]] = {}
    for name_bytes, value_bytes in received:
        name = name_bytes.decode("latin-1").lower()
        if name not in _NOT_FORWARDED and name not in INTERNAL_UPSTREAM_HEADERS:
            grouped.setdefault(name, []).append(value_bytes.decode("latin-1"))
    headers = MultiValueMap({name: _forwarded_header_value(name, values) for name, values in grouped.items()})
    simulated = build_upstream_headers(
        request, auth, inject_simulator_identity_headers=cfg.inject_simulator_identity_headers
    )
    for key, value in simulated.items():
        if key.lower() not in grouped and key.lower() != "x-forwarded-for" and key.lower() not in _NOT_FORWARDED:
            headers[key.lower()] = value
    if cfg.propagate_simulator_correlation_id and correlation_id:
        headers.setdefault("x-correlation-id", correlation_id)
    return headers


def _request(rng: random.Random, cfg: GatewayConfig, *, sanitize: bool) -> Request:
    headers = [(rng.choice(NAMES), rng.choice(VALUES)) for _ in range(rng.randrange(10))]
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api",
        "headers": headers,
        "client": (rng.choice(["127.0.0.1", "10.1.2.3"]), 1234),
        "app": SimpleNamespace(state=SimpleNamespace()),
    }
    if sanitize:
        sanitize_forwarding(scope, cfg)
    return Request(scope)


def _state(headers: MultiValueMap) -> tuple:
    return list(headers), headers.as_dict_lists(), headers._stored


@pytest.mark.parametrize("seed", range(30))
def test_initial_headers_match_the_full_merge(seed: int) -> None:
    rng = random.Random(seed)
    auth = AuthContext(claims={"sub": "user", "email": "u@example.test"}, subscription=None, subscription_products=[])
    for _ in range(40):
        cfg = GatewayConfig(
            allow_anonymous=True,
            inject_simulator_identity_headers=rng.random() < 0.3,
            propagate_simulator_correlation_id=rng.random() < 0.5,
            network_security={
                "trusted_proxy_cidrs": rng.choice([[], ["10.0.0.0/8"]]),
                "allow_simulated_forwarded_headers": rng.random() < 0.5,
            },
            client_certificate={"allow_simulated_headers": rng.random() < 0.5},
        )
        request = _request(rng, cfg, sanitize=rng.random() < 0.8)
        correlation_id = rng.choice([None, "corr"])
        expected = _state(_reference(request, auth, cfg, correlation_id))
        assert _state(_initial_upstream_headers(request, auth, cfg, correlation_id)) == expected
