"""The unversioned route index may only narrow the scan, never decide.

Unversioned routes are filed in a trie by their literal leading segments. These tests compare the indexed
`resolve_route` with the linear scan (`use_index=False`) on randomised flat configurations, check that every
route that can match is among the candidates, and check the edits a live configuration can take between
requests.
"""

from __future__ import annotations

import random
from typing import Any

import pytest
from starlette.requests import Request

import app.proxy as proxy
from app.config import ApiConfig, GatewayConfig, RouteConfig

PREFIXES = [
    "/",
    "",
    "/api",
    "/API",
    "/api/v1",
    "/api/v2",
    "/Api/V1",
    "/api//v1",
    "/svc1",
    "/svc2",
    "/{tenant}",
    "/{tenant}/api",
    "/*",
    "/{*rest}",
    "/a/b/c/d",
]
TEMPLATES = [
    None,
    "/",
    "/items",
    "/Items",
    "/items/{id}",
    "/items/{id}/detail",
    "/{id}",
    "/{*rest}",
    "/*",
    "/x//y",
    "/items?expand={expand}",
    "/items/{id}?mode=full",
    "//[bad",
]
PATHS = [
    "/",
    "/api",
    "/API/items",
    "/api/v1/items",
    "/api/V1/items/7",
    "/api/v2/items/7/detail",
    "/api//v1/items",
    "/svc1/items",
    "/svc2/Items/9",
    "/tenant/api/items",
    "/anything/else",
    "/a/b/c/d/items",
    "/a/b/c",
    "/api/v1/x//y",
    "/items",
    "/api/v1/items/",
]


def _route(rng: random.Random, index: int) -> RouteConfig:
    prefix = rng.choice(PREFIXES)
    template = rng.choice(TEMPLATES)
    if template == "//[bad" and rng.random() < 0.9:
        template = "/items"  # an unsplittable template is rare, so most configurations stay usable
    return RouteConfig(
        name=f"route-{index}",
        path_prefix=prefix,
        api_path_prefix=rng.choice([prefix, prefix, None]) if template is not None else None,
        url_template=template,
        methods=rng.choice([None, None, ["GET"], ["POST"]]),
        host_match=rng.choice([[], [], [], ["gateway.test"], ["other.example"]]),
        api_id=rng.choice([None, "alpha"]),
        upstream_base_url="http://backend.test",
    )


def _config(rng: random.Random, size: int) -> GatewayConfig:
    routes: list[RouteConfig] = []
    for index in range(size):
        if routes and rng.random() < 0.15:
            routes.append(rng.choice(routes).model_copy(update={"name": f"route-{index}"}))  # an exact tie
        else:
            routes.append(_route(rng, index))
    return GatewayConfig(
        routes=routes,
        apis={"alpha": ApiConfig(name="alpha", path="alpha", upstream_base_url="http://backend.test")},
    )


def _request(path: str, method: str = "GET", query: str = "", host: str = "gateway.test") -> Request:
    return Request(
        {
            "type": "http",
            "method": method,
            "path": path,
            "raw_path": path.encode(),
            "query_string": query.encode(),
            "headers": [(b"host", host.encode())],
            "scheme": "http",
            "server": ("gateway.test", 80),
        }
    )


def _outcome(cfg: GatewayConfig, request: Request, *, use_index: bool) -> Any:
    try:
        result = proxy.resolve_route(cfg, request, use_index=use_index)
    except Exception as exc:  # the same exception must come out of both paths
        return ("raised", type(exc).__name__, str(exc))
    if result is None:
        return None
    return (
        id(result.route),
        result.upstream_path,
        result.matched_parameters,
        result.matched_query_parameters,
    )


def _assert_same(cfg: GatewayConfig, rng: random.Random) -> bool:
    path = rng.choice(PATHS)
    method = rng.choice(["GET", "GET", "POST"])
    query = rng.choice(["", "expand=1", "mode=full", "mode=other"])
    host = rng.choice(["gateway.test", "gateway.test", "other.example"])
    indexed = _outcome(cfg, _request(path, method, query, host), use_index=True)
    linear = _outcome(cfg, _request(path, method, query, host), use_index=False)
    assert indexed == linear, (path, method, query, host)
    return isinstance(indexed, tuple) and indexed[0] != "raised"


def _assign(rng: random.Random, cfg: GatewayConfig, name: str, values: list[Any]) -> None:
    setattr(rng.choice(cfg.routes), name, rng.choice(values))


def _remove(rng: random.Random, cfg: GatewayConfig) -> None:
    if len(cfg.routes) > 1:
        cfg.routes.remove(rng.choice(cfg.routes))


MUTATIONS = [
    lambda rng, cfg: _assign(rng, cfg, "path_prefix", PREFIXES),
    lambda rng, cfg: _assign(rng, cfg, "api_path_prefix", [*PREFIXES, None]),
    lambda rng, cfg: _assign(rng, cfg, "url_template", TEMPLATES[:-1]),
    lambda rng, cfg: _assign(rng, cfg, "api_version_set", [None, "ghost"]),
    lambda rng, cfg: _assign(rng, cfg, "host_match", [[], ["other.example"]]),
    lambda rng, cfg: rng.shuffle(cfg.routes),
    lambda rng, cfg: cfg.routes.append(_route(rng, len(cfg.routes))),
    _remove,
    lambda rng, cfg: cfg.routes.reverse(),
]


@pytest.mark.parametrize("seed", range(10))
def test_indexed_flat_routing_selects_what_the_linear_scan_selects(seed: int) -> None:
    rng = random.Random(1000 + seed)
    hits = total = 0
    for _ in range(25):
        cfg = _config(rng, rng.randint(1, 60))
        for _ in range(5):
            for _ in range(20):
                hits += _assert_same(cfg, rng)
                total += 1
            rng.choice(MUTATIONS)(rng, cfg)
    assert hits > total // 10  # a generator that only produced misses would prove nothing


@pytest.mark.parametrize("seed", range(10))
def test_every_route_that_can_match_is_a_candidate(seed: int) -> None:
    rng = random.Random(2000 + seed)
    for _ in range(40):
        cfg = _config(rng, rng.randint(1, 50))
        entries = [(index, route) for index, route in enumerate(cfg.routes) if not route.api_version_set]
        try:
            root = proxy._build_trie(entries)
        except ValueError:  # pragma: no cover - guarded inside _literal_leading_segments
            pytest.fail("building the trie must not raise")
        for path in PATHS:
            offered = [index for index, _ in proxy._trie_candidates(root, path)]
            assert offered == sorted(offered), "candidates must come in declaration order"
            for index, route in entries:
                try:
                    matched = route.match(method="GET", path=path, query={}) is not None
                    matched_any_method = route.match(method="POST", path=path, query={"expand": "1"}) is not None
                except ValueError:
                    continue
                if matched or matched_any_method:
                    assert index in offered, (route.path_prefix, route.api_path_prefix, route.url_template, path)


def test_a_thousand_distinct_prefixes_evaluate_only_the_routes_that_share_the_request_prefix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    routes = [
        RouteConfig(
            name=f"r{i}-{j}",
            path_prefix=f"/svc{i}",
            api_path_prefix=f"/svc{i}",
            url_template=f"/resource-{j}/{{id}}",
            upstream_base_url="http://backend.test",
        )
        for i in range(200)
        for j in range(5)
    ]
    cfg = GatewayConfig(routes=routes)
    calls = 0
    original = RouteConfig.match

    def counting(self: RouteConfig, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        return original(self, **kwargs)

    monkeypatch.setattr(RouteConfig, "match", counting)
    for path, expected in (("/svc0/resource-0/1", "r0-0"), ("/svc199/resource-4/1", "r199-4"), ("/nowhere/x/1", None)):
        calls = 0
        result = proxy.resolve_route(cfg, _request(path))
        assert (result.route.name if result else None) == expected
        assert calls <= 5
        calls = 0
        proxy.resolve_route(cfg, _request(path), use_index=False)
        assert calls == 1000


def test_ties_across_nodes_keep_declaration_order() -> None:
    # Equal precedence from a literal at depth one, one at depth two and one in the root list.
    def route(name: str, prefix: str, template: str) -> RouteConfig:
        return RouteConfig(
            name=name,
            path_prefix=prefix,
            api_path_prefix=prefix,
            url_template=template,
            upstream_base_url="http://backend.test",
        )

    rng = random.Random(5)
    shapes = [("/api", "/{id}"), ("/api/v1", "/items"), ("/", "/api/{id}"), ("/api", "/v1"), ("/{x}", "/v1/{id}")]
    for _ in range(100):
        routes = [route(f"r{i}", *rng.choice(shapes)) for i in range(rng.randint(2, 7))]
        cfg = GatewayConfig(routes=routes)
        for path in ("/api/v1", "/API/V1/items", "/api/v1/zzz", "/api/v1/items/x"):
            assert _outcome(cfg, _request(path), use_index=True) == _outcome(cfg, _request(path), use_index=False)


def _selected(cfg: GatewayConfig, path: str) -> str | None:
    """The route the indexed scan picks, after checking the linear scan picks the same."""
    indexed = proxy.resolve_route(cfg, _request(path))
    linear = proxy.resolve_route(cfg, _request(path), use_index=False)
    assert (indexed.route if indexed else None) is (linear.route if linear else None)
    return indexed.route.name if indexed else None


@pytest.mark.parametrize(
    ("field", "value", "now_served", "no_longer_served"),
    [
        # api_path_prefix is the effective prefix here, so a new one moves the route.
        ("api_path_prefix", "/moved", "/moved/items", "/old/items"),
        ("url_template", "/moved", "/old/moved", "/old/items"),
        # path_prefix is shadowed by api_path_prefix: the route stays where it was.
        ("path_prefix", "/moved", "/old/items", "/moved/items"),
        # A version set makes it a versioned route, which no request names.
        ("api_version_set", "ghost", None, "/old/items"),
    ],
)
def test_assigning_an_indexed_field_is_seen_on_the_next_request(
    field: str, value: str, now_served: str | None, no_longer_served: str
) -> None:
    edited = RouteConfig(
        name="edited",
        path_prefix="/old",
        api_path_prefix="/old",
        url_template="/items",
        upstream_base_url="http://backend.test",
    )
    other = RouteConfig(
        name="other",
        path_prefix="/other",
        api_path_prefix="/other",
        url_template="/items",
        upstream_base_url="http://backend.test",
    )
    cfg = GatewayConfig(routes=[other, edited])
    assert _selected(cfg, "/old/items") == "edited"
    setattr(edited, field, value)
    if now_served is not None:
        assert _selected(cfg, now_served) == "edited"
    assert _selected(cfg, no_longer_served) is None


def test_replacing_a_route_with_an_equal_copy_and_replacing_the_list_are_seen() -> None:
    first = RouteConfig(name="first", path_prefix="/a", url_template="/x", upstream_base_url="http://b")
    cfg = GatewayConfig(routes=[first])
    assert proxy.resolve_route(cfg, _request("/a/x")).route is first
    cfg.routes[:] = [first.model_copy()]
    assert proxy.resolve_route(cfg, _request("/a/x")).route is cfg.routes[0]
    cfg.routes = [RouteConfig(name="new", path_prefix="/b", url_template="/x", upstream_base_url="http://b")]
    assert proxy.resolve_route(cfg, _request("/a/x")) is None
    assert proxy.resolve_route(cfg, _request("/b/x")).route.name == "new"


def test_an_unsplittable_template_raises_where_the_linear_scan_raises() -> None:
    bad = RouteConfig(name="bad", path_prefix="/a", url_template="//[bad", upstream_base_url="http://b")
    good = RouteConfig(name="good", path_prefix="/a", url_template="/x", upstream_base_url="http://b")
    cfg = GatewayConfig(routes=[good, bad])
    indexed = _outcome(cfg, _request("/a/x"), use_index=True)
    linear = _outcome(cfg, _request("/a/x"), use_index=False)
    assert indexed == linear
    assert indexed[0] == "raised"
