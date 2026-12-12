"""The route index must select exactly what the linear route scan selects.

The index is a superset pre-filter derived from route order and five route
fields. These tests compare it against the linear scan (`use_index=False`) on
varied configurations, and check that every kind of configuration edit is
seen on the next request.
"""

import random

import pytest
from starlette.requests import Request

import app.config as config_module
import app.proxy as proxy
from app.config import (
    ApiConfig,
    ApiRevisionConfig,
    ApiVersioningScheme,
    ApiVersionSetConfig,
    GatewayConfig,
    OperationConfig,
    RouteConfig,
)

PREFIXES = ["/catalog", "/Catalog", "/catalog/sub", "/orders", "/"]
VERSIONS = [None, "v1", "V1", "v2", "2024-01-01"]
TEMPLATES = [
    "/resources/{id}",
    "/Resources/{id}",
    "/resources",
    "/resources/{id}/detail",
    "/items/{id}",
    "/{id}",
    "/{id}/detail",
    "/{*rest}",
    "/*",
    "/",
    "/resources/{id}?expand={expand}",
    "/resources/{id}?mode=full",
    "/sub/{id}",
    "/v1/resources/{id}",
    None,
]
VERSION_SETS = {
    "hdr": ApiVersionSetConfig(
        display_name="Header", versioning_scheme=ApiVersioningScheme.Header, version_header_name="api-version"
    ),
    "qry": ApiVersionSetConfig(
        display_name="Query", versioning_scheme=ApiVersioningScheme.Query, version_query_name="api-version"
    ),
    "seg": ApiVersionSetConfig(display_name="Segment", versioning_scheme=ApiVersioningScheme.Segment),
    "seg2": ApiVersionSetConfig(display_name="Segment two", versioning_scheme=ApiVersioningScheme.Segment),
}


def _random_route(rng: random.Random, index: int) -> RouteConfig:
    prefix = rng.choice(PREFIXES)
    return RouteConfig(
        name=f"route-{index}",
        path_prefix=prefix,
        # Some routes have no API prefix, so the effective prefix is path_prefix.
        api_path_prefix=rng.choice([prefix, prefix, None]),
        url_template=rng.choice(TEMPLATES),
        methods=rng.choice([None, None, ["GET"], ["POST"], ["get", "POST"]]),
        host_match=rng.choice([[], [], [], ["gateway.test"], ["forwarded.test"], ["*.test"], ["other.example"]]),
        api_protocols=rng.choice([None, None, ["https"], ["HTTP"], ["http", "https"]]),
        api_id=rng.choice([None, "alpha", "beta"]),
        api_version_set=rng.choice([None, "hdr", "qry", "seg", "seg", "seg2", "ghost"]),
        api_version=rng.choice(VERSIONS),
        upstream_base_url="http://backend.test",
    )


def _random_config(rng: random.Random) -> GatewayConfig:
    routes: list[RouteConfig] = []
    for index in range(rng.randint(1, 30)):
        if routes and rng.random() < 0.15:
            # An exact copy makes an exact precedence tie with an earlier route.
            routes.append(rng.choice(routes).model_copy(update={"name": f"route-{index}"}))
        else:
            routes.append(_random_route(rng, index))
    apis = {
        api_id: ApiConfig(
            name=api_id, path=api_id, upstream_base_url="http://backend.test", is_online=rng.choice([None, True, False])
        )
        for api_id in ("alpha", "beta")
    }
    return GatewayConfig(routes=routes, apis=apis, api_version_sets=dict(VERSION_SETS))


def _random_request(rng: random.Random) -> dict:
    prefix = rng.choice(["/catalog", "/CATALOG", "/catalog/sub", "/orders", ""])
    version_segment = rng.choice(["", "", "/v1", "/V1", "/v2", "/2024-01-01", "/v9"])
    operation = rng.choice(
        [
            "/resources/42",
            "/RESOURCES/42",
            "/resources",
            "/resources/42/detail",
            "/items/7",
            "/42",
            "/sub/1",
            "/v1/resources/42",
            "",
            "/a/b/c",
        ]
    )
    path = (prefix + version_segment + operation) or "/"
    if rng.random() < 0.2:
        path += "/"
    query = rng.choice(["", "api-version=v1", "api-version=v2", "api-version=V1", "api-version=nope"])
    query += rng.choice(["", "&expand=all", "&mode=full", "&mode=partial"])
    headers = {"host": "gateway.test"}
    if rng.random() < 0.6:
        headers["api-version"] = rng.choice(["v1", "V1", "v2", "2024-01-01", "missing"])
    if rng.random() < 0.25:
        headers["x-forwarded-host"] = rng.choice(["forwarded.test", "other.example", "unknown.example"])
    if rng.random() < 0.25:
        headers["x-forwarded-proto"] = "https"
    return {
        "method": rng.choice(["GET", "GET", "POST"]),
        "path": path,
        "query": query.lstrip("&"),
        "headers": headers,
    }


def _request(method="GET", path="/catalog/resources/42", query="", headers=None) -> Request:
    values = headers if headers is not None else {"host": "gateway.test", "api-version": "v2"}
    return Request(
        {
            "type": "http",
            "method": method,
            "path": path,
            "raw_path": path.encode(),
            "query_string": query.encode(),
            "headers": [(key.encode(), value.encode()) for key, value in values.items()],
            "scheme": "http",
            "server": ("gateway.test", 80),
        }
    )


def _summary(result):
    if result is None:
        return None
    return (
        id(result.route),
        result.upstream_path,
        result.api_version,
        result.matched_parameters,
        result.matched_query_parameters,
        result.gateway_id,
    )


def _assert_same(cfg: GatewayConfig, spec: dict) -> bool:
    indexed = proxy.resolve_route(cfg, _request(**spec))
    linear = proxy.resolve_route(cfg, _request(**spec), use_index=False)
    assert _summary(indexed) == _summary(linear), spec
    return indexed is not None


def _remove_route(rng: random.Random, cfg: GatewayConfig) -> None:
    if len(cfg.routes) > 1:
        cfg.routes.remove(rng.choice(cfg.routes))


MUTATIONS = [
    lambda rng, cfg: setattr(rng.choice(cfg.routes), "api_version", rng.choice(VERSIONS)),
    lambda rng, cfg: setattr(rng.choice(cfg.routes), "api_version_set", rng.choice([None, "hdr", "seg", "ghost"])),
    lambda rng, cfg: setattr(rng.choice(cfg.routes), "api_path_prefix", rng.choice([*PREFIXES, None])),
    lambda rng, cfg: setattr(rng.choice(cfg.routes), "path_prefix", rng.choice(PREFIXES)),
    lambda rng, cfg: setattr(rng.choice(cfg.routes), "url_template", rng.choice(TEMPLATES)),
    lambda rng, cfg: setattr(rng.choice(cfg.routes), "host_match", rng.choice([[], ["forwarded.test"]])),
    lambda rng, cfg: rng.shuffle(cfg.routes),
    lambda rng, cfg: cfg.routes.append(_random_route(rng, len(cfg.routes))),
    _remove_route,
]


def test_index_selects_what_the_linear_scan_selects():
    rng = random.Random(20261212)
    hits = 0
    total = 0
    for _ in range(120):
        cfg = _random_config(rng)
        for _ in range(4):
            for _ in range(25):
                hits += _assert_same(cfg, _random_request(rng))
                total += 1
            rng.choice(MUTATIONS)(rng, cfg)
    # Guard against a generator that only ever produces misses.
    assert hits > total // 10


def test_index_keeps_declaration_order_across_sub_lists():
    # Nested prefixes put routes with identical precedence in different
    # sub-lists (a literal at depth 1, a literal at depth 2, and the rest list),
    # so only a declaration-ordered merge keeps the linear tie-break.
    rng = random.Random(7)
    templates = ["/sub/{id}", "/{id}", "/sub/resources", "/resources", "/{*rest}", "/sub/{*rest}", "/*"]
    paths = ["/catalog/sub/42", "/catalog/sub/resources", "/catalog/SUB/x/y", "/catalog/resources", "/catalog/42"]
    for _ in range(150):
        routes = []
        for index in range(rng.randint(2, 8)):
            prefix = rng.choice(["/catalog", "/catalog/sub", "/Catalog"])
            routes.append(
                RouteConfig(
                    name=f"route-{index}",
                    path_prefix=prefix,
                    api_path_prefix=prefix,
                    url_template=rng.choice(templates),
                    upstream_base_url="http://backend.test",
                    api_version_set="hdr",
                    api_version="v2",
                )
            )
        cfg = GatewayConfig(routes=routes, api_version_sets=dict(VERSION_SETS))
        for path in paths:
            _assert_same(cfg, {"path": path, "headers": {"host": "gateway.test", "api-version": "v2"}})


def _version_set(header="api-version"):
    return ApiVersionSetConfig(
        display_name="Catalog",
        versioning_scheme=ApiVersioningScheme.Header,
        version_header_name=header,
        version_query_name=header,
    )


def _route(name, version, *, prefix="/catalog", template="/resources/{id}", version_set="catalog", **extra):
    return RouteConfig(
        name=name,
        path_prefix=prefix,
        api_path_prefix=prefix,
        url_template=template,
        methods=["GET"],
        upstream_base_url="http://backend.test",
        api_version_set=version_set,
        api_version=version,
        **extra,
    )


def _config(*routes, apis=None):
    return GatewayConfig(
        routes=list(routes),
        apis=apis or {},
        api_version_sets={"catalog": _version_set(), "other": _version_set("other-version")},
    )


def _selected(cfg):
    result = proxy.resolve_route(cfg, _request())
    linear = proxy.resolve_route(cfg, _request(), use_index=False)
    assert _summary(result) == _summary(linear)
    return None if result is None else result.route.name


@pytest.mark.parametrize(
    ("initial", "field", "value"),
    [
        # Each moves `edited` into the requested bucket or sub-bucket, where it
        # wins the tie on declaration order. A stale index would leave it out.
        ({"version": "v1"}, "api_version", "v2"),
        ({"version": "v2", "version_set": "other"}, "api_version_set", "catalog"),
        ({"version": "v2", "prefix": "/"}, "api_path_prefix", "/catalog"),
        ({"version": "v2", "template": "/other/{id}"}, "url_template", "/resources/{id}"),
    ],
)
def test_assigning_an_indexed_field_is_seen_on_the_next_request(initial, field, value):
    initial = dict(initial)
    version = initial.pop("version")
    edited = _route("edited", version, **initial)
    cfg = _config(edited, _route("v1", "v1"), _route("v2", "v2"))
    assert _selected(cfg) == "v2"
    setattr(edited, field, value)
    assert _selected(cfg) == "edited"


def test_assigning_path_prefix_is_seen_when_it_is_the_effective_prefix():
    edited = _route("edited", "v2", prefix="/")
    edited.api_path_prefix = None
    cfg = _config(edited, _route("v2", "v2"))
    assert _selected(cfg) == "v2"
    edited.path_prefix = "/catalog"
    assert _selected(cfg) == "edited"


def test_reordering_routes_in_place_is_seen():
    cfg = _config(_route("first", "v2"), _route("second", "v2"))
    assert _selected(cfg) == "first"
    cfg.routes.reverse()
    assert _selected(cfg) == "second"


def test_replacing_routes_in_place_with_equal_copies_is_seen():
    first, second = _route("first", "v2"), _route("second", "v2")
    cfg = _config(first, second)
    assert proxy.resolve_route(cfg, _request()).route is first
    # Same length, and the copies compare equal to the originals.
    cfg.routes[:] = [first.model_copy(), second.model_copy()]
    assert cfg.routes[0] == first
    result = proxy.resolve_route(cfg, _request())
    assert result is not None and result.route is cfg.routes[0] and result.route is not first


def test_appending_and_removing_routes_is_seen():
    v2 = _route("v2", "v2")
    cfg = _config(_route("v1", "v1"), v2)
    assert _selected(cfg) == "v2"
    cfg.routes.append(_route("literal", "v2", template="/resources/42"))
    assert _selected(cfg) == "literal"
    cfg.routes.remove(v2)
    cfg.routes.pop()
    assert _selected(cfg) is None


def test_replacing_the_routes_list_is_seen():
    cfg = _config(_route("old", "v2"))
    assert _selected(cfg) == "old"
    cfg.routes = [_route("new", "v2")]
    assert _selected(cfg) == "new"


def _live_edits():
    def host(cfg):
        cfg.routes[0].host_match = ["elsewhere.test"]

    def protocol(cfg):
        cfg.routes[0].api_protocols = ["https"]

    def method(cfg):
        cfg.routes[0].methods = ["POST"]

    def offline(cfg):
        cfg.apis["catalog"].is_online = False

    def scheme(cfg):
        # Under Segment the request names no version and there is no Original.
        cfg.api_version_sets["catalog"].versioning_scheme = ApiVersioningScheme.Segment

    return [host, protocol, method, offline, scheme]


@pytest.mark.parametrize("edit", _live_edits(), ids=lambda edit: edit.__name__)
def test_live_fields_are_not_indexed(edit):
    cfg = _config(
        _route("v2", "v2", api_id="catalog"),
        apis={"catalog": ApiConfig(name="catalog", path="catalog", upstream_base_url="http://backend.test")},
    )
    assert _selected(cfg) == "v2"
    built = proxy._route_indexes[id(cfg.routes)]
    edit(cfg)
    assert _selected(cfg) is None
    # These edits do not rebuild the index; they are read live.
    assert proxy._route_indexes[id(cfg.routes)] is built


def test_unindexed_field_writes_do_not_invalidate_the_index():
    route = _route("v2", "v2")
    cfg = _config(route)
    assert _selected(cfg) == "v2"
    built = proxy._route_indexes[id(cfg.routes)]
    generation = config_module.route_index_generation()
    route.name = "renamed"
    route.policies_xml = "<policies />"
    assert config_module.route_index_generation() == generation
    assert _selected(cfg) == "renamed"
    assert proxy._route_indexes[id(cfg.routes)] is built


def test_revision_requests_use_the_linear_scan(monkeypatch):
    definition = {
        "name": "catalog",
        "path": "catalog",
        "upstream_base_url": "http://backend.test",
        "operations": {"rev": {"name": "rev", "method": "GET", "url_template": "/rev-only/{id}"}},
    }
    cfg = GatewayConfig(
        apis={
            "catalog": ApiConfig(
                name="catalog",
                path="catalog",
                upstream_base_url="http://backend.test",
                operations={"get": OperationConfig(name="get", method="GET", url_template="/resources/{id}")},
                revisions={"2": ApiRevisionConfig(revision="2", is_online=True, definition=definition)},
            )
        }
    )
    cfg.routes = cfg.materialize_routes()
    indexed_lists = []
    original = proxy._route_index

    def tracked(routes):
        indexed_lists.append(routes)
        return original(routes)

    monkeypatch.setattr(proxy, "_route_index", tracked)
    result = proxy.resolve_route(cfg, _request(path="/catalog;rev=2/rev-only/7", headers={"host": "gateway.test"}))
    assert result is not None and result.matched_parameters == {"id": "7"}
    assert indexed_lists == []
    current = proxy.resolve_route(cfg, _request(path="/catalog/resources/7", headers={"host": "gateway.test"}))
    assert current is not None and indexed_lists == [cfg.routes]


def test_index_cache_is_bounded_and_eviction_only_rebuilds():
    proxy._route_indexes.clear()
    configs = [_config(_route(f"route-{index}", "v2")) for index in range(proxy._ROUTE_INDEX_CACHE_SIZE * 3)]
    for index, cfg in enumerate(configs):
        assert _selected(cfg) == f"route-{index}"
        assert len(proxy._route_indexes) <= proxy._ROUTE_INDEX_CACHE_SIZE
    assert id(configs[0].routes) not in proxy._route_indexes
    assert _selected(configs[0]) == "route-0"
    assert id(configs[0].routes) in proxy._route_indexes
