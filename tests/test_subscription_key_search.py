"""Authenticating a call searches the subscriptions once per key, and only within that call.

`authenticate_request` asked for the same key's subscription up to six times,
each a walk over every subscription. `_subscription_by_key` keeps what each key
found while one call is authenticated, and nothing after it.
"""

import random
from typing import Any

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app import security
from app.config import GatewayConfig, RouteConfig, SubscriptionConfig
from app.gateway_errors import GatewayError

STATES = ["active", "suspended", "cancelled", "submitted"]


def _request(headers: list[tuple[bytes, bytes]], query: bytes = b"") -> Request:
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/echo/item",
        "raw_path": b"/echo/item",
        "query_string": query,
        "headers": [(b"host", b"gateway.test"), *headers],
        "scheme": "http",
        "server": ("gateway.test", 80),
        "client": ("127.0.0.1", 1234),
    }
    return Request(scope)


def _config(rng: random.Random) -> GatewayConfig:
    subscriptions: dict[str, Any] = {}
    for index in range(rng.randint(0, 12)):
        primary = rng.choice(["k1", "k2", "k3", f"key-{index}"])
        scope = rng.choice([{}, {"scope": "api", "api_id": "echo"}, {"all_apis": True, "scope": "all-apis"}])
        products = rng.sample(["starter", "open", "gold"], rng.randint(0, 2)) if not scope else []
        subscriptions[f"s{index}"] = {
            "id": f"sub-{index}",
            "name": f"S{index}",
            "keys": {"primary": primary, "secondary": rng.choice(["k1", "k4", f"key-{index}-2"])},
            "state": rng.choice(STATES),
            "products": products,
            **scope,
        }
    legacy = {key: {"id": f"legacy-{key}", "name": key} for key in rng.sample(["k1", "k5", "k6"], rng.randint(0, 2))}
    return GatewayConfig.model_validate(
        {
            "allow_anonymous": rng.random() < 0.7,
            "products": {
                "starter": {"name": "Starter", "require_subscription": True},
                "open": {"name": "Open", "require_subscription": False},
                "gold": {"name": "Gold", "require_subscription": True},
            },
            "subscription": {
                "required": rng.random() < 0.8,
                "keys": legacy,
                "subscriptions": subscriptions,
                "bypass": [{"header": "x-bypass", "value": "yes"}] if rng.random() < 0.2 else [],
            },
        }
    )


def _route(rng: random.Random) -> RouteConfig:
    return RouteConfig(
        name="echo",
        path_prefix="/echo",
        upstream_base_url="http://backend.test",
        api_id="echo",
        products=rng.sample(["starter", "open", "gold"], rng.randint(0, 2)),
        subscription_required=rng.choice([None, True, False]),
    )


def _call(rng: random.Random) -> Request:
    key = rng.choice([b"k1", b"k2", b"k3", b"k4", b"k5", b"key-1", b"nope", b""]).decode()
    headers = []
    if rng.random() < 0.6:
        headers.append((b"ocp-apim-subscription-key", key.encode()))
    if rng.random() < 0.1:
        headers.append((b"x-bypass", b"yes"))
    query = f"subscription-key={key}".encode() if rng.random() < 0.4 else b""
    return _request(headers, query)


def _outcome(config: GatewayConfig, request: Request, route: RouteConfig) -> Any:
    try:
        auth = security.authenticate_request(request, config, {}, route)
    except (HTTPException, GatewayError) as exc:
        return type(exc).__name__, getattr(exc, "status_code", None), str(exc), getattr(exc, "detail", None)
    return (
        auth.claims,
        auth.subscription.model_dump() if auth.subscription else None,
        auth.subscription_products,
        auth.subscription_scope,
        auth.subscription_api_id,
    )


def _searching_every_time(config: GatewayConfig, key: str):
    return config.subscription.lookup_subscription_by_key(key)


def test_authentication_matches_searching_every_time(monkeypatch) -> None:
    rng = random.Random(20261219)
    cases = 0
    for _ in range(1500):
        config, route, request = _config(rng), _route(rng), _call(rng)
        shared = _outcome(config, request, route)
        with monkeypatch.context() as patched:
            patched.setattr(security, "_subscription_by_key", _searching_every_time)
            unshared = _outcome(config, request, route)
        assert shared == unshared
        cases += 1
    assert cases == 1500


def test_identity_by_key_matches_the_configuration_lookup() -> None:
    rng = random.Random(7)
    for _ in range(500):
        config = _config(rng)
        for key in ["k1", "k2", "k3", "k4", "k5", "k6", "key-1", "nope", ""]:
            expected = config.subscription.lookup_identity_by_key(key)
            got = security._identity_by_key(config, key)
            assert (got.model_dump() if got else None) == (expected.model_dump() if expected else None)


def _counting(monkeypatch) -> list[str]:
    searched: list[str] = []
    original = SubscriptionConfig.lookup_subscription_by_key

    def counted(self, key):
        searched.append(key)
        return original(self, key)

    monkeypatch.setattr(SubscriptionConfig, "lookup_subscription_by_key", counted)
    return searched


def _two_subscriptions() -> GatewayConfig:
    return GatewayConfig.model_validate(
        {
            "allow_anonymous": True,
            "products": {"starter": {"name": "Starter"}},
            "subscription": {
                "subscriptions": {
                    "one": {
                        "id": "sub-one",
                        "name": "One",
                        "keys": {"primary": "k1", "secondary": "k1b"},
                        "products": ["starter"],
                    },
                    "two": {
                        "id": "sub-two",
                        "name": "Two",
                        "keys": {"primary": "k2", "secondary": "k2b"},
                        "products": ["starter"],
                    },
                }
            },
        }
    )


def _starter_route() -> RouteConfig:
    return RouteConfig(name="echo", path_prefix="/echo", upstream_base_url="http://b.test", products=["starter"])


def test_one_search_per_authenticated_call(monkeypatch) -> None:
    config, route = _two_subscriptions(), _starter_route()
    searched = _counting(monkeypatch)
    auth = security.authenticate_request(_request([(b"ocp-apim-subscription-key", b"k2")]), config, {}, route)
    assert auth.subscription is not None and auth.subscription.id == "sub-two"
    assert searched == ["k2"]
    security.authenticate_request(_request([(b"ocp-apim-subscription-key", b"k2")]), config, {}, route)
    assert searched == ["k2", "k2"], "the next call searches again"


def test_an_edit_between_calls_is_seen(monkeypatch) -> None:
    config, route = _two_subscriptions(), _starter_route()
    request = _request([(b"ocp-apim-subscription-key", b"k1")])
    assert security.authenticate_request(request, config, {}, route).subscription.id == "sub-one"
    config.subscription.subscriptions["one"].state = "suspended"
    with pytest.raises(GatewayError):
        security.authenticate_request(request, config, {}, route)
    config.subscription.subscriptions["one"].state = "active"
    config.subscription.subscriptions["one"].keys.primary = "k9"
    with pytest.raises(GatewayError):
        security.authenticate_request(request, config, {}, route)
    config.subscription.subscriptions["two"].keys.primary = "k1"
    assert security.authenticate_request(request, config, {}, route).subscription.id == "sub-two"


def test_nothing_is_kept_outside_authentication(monkeypatch) -> None:
    config, route = _two_subscriptions(), _starter_route()
    searched = _counting(monkeypatch)
    request = _request([(b"ocp-apim-subscription-key", b"k1")])
    security.validate_subscription_key(request, config, route)
    security.validate_subscription_key(request, config, route)
    assert searched == ["k1", "k1", "k1", "k1"]
    assert security._KEYS_FOUND.get() is None
