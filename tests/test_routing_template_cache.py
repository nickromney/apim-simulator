"""Template parsing is cached; a cached answer must equal a fresh parse.

`_template_parts` and `_template_parameter` are pure functions of template
text. Each is compared with its uncached body over more inputs than the cache
holds, visiting every input twice so evicted entries are parsed again.
"""

from __future__ import annotations

from app.config import RouteConfig, _template_parameter, _template_parts

TEMPLATES = [
    "",
    "/",
    "orders",
    " /orders/{id} ",
    "/orders/{id}?expand={expand}",
    "/orders/{id}?expand={expand}&expand=again&empty=",
    "/files/{*path}",
    "/files/*",
    "/a%2Fb/{id}#fragment",
    "/q?a=1&A=2&b",
    "?only=query",
    "/{}/{*}/{a}{b}",
]
SEGMENTS = ["*", "{id}", "{*path}", "{*}", "{}", "{a}{b}", "literal", "", "{ID}", "{a b}", "{{x}}"]


def test_cached_template_parts_equal_a_fresh_parse_across_eviction() -> None:
    templates = TEMPLATES + [f"/resource-{index}/{{id}}?page={{page}}&n={index}" for index in range(1500)]
    for _ in range(2):
        for template in templates:
            assert _template_parts(template) == _template_parts.__wrapped__(template)


def test_cached_template_parameter_equals_a_fresh_parse_across_eviction() -> None:
    segments = SEGMENTS + [f"{{name{index}}}" for index in range(1500)]
    for _ in range(2):
        for segment in segments:
            assert _template_parameter(segment) == _template_parameter.__wrapped__(segment)


def test_cached_parts_cannot_be_changed_by_a_caller() -> None:
    path, query = _template_parts("/orders/{id}?expand={expand}")
    assert (path, query) == ("/orders/{id}", (("expand", "{expand}"),))
    assert isinstance(query, tuple)


def test_a_changed_template_is_matched_as_changed() -> None:
    route = RouteConfig(
        name="orders",
        path_prefix="/shop",
        api_path_prefix="/shop",
        url_template="/orders/{id}",
        upstream_base_url="http://backend.test",
    )
    first = route.match(method="GET", path="/shop/orders/7")
    assert first is not None and first.parameters == {"id": "7"}
    first.parameters["id"] = "changed by caller"

    again = route.match(method="GET", path="/shop/orders/7")
    assert again is not None and again.parameters == {"id": "7"}

    route.url_template = "/orders/{order}?view={view}"
    assert route.match(method="GET", path="/shop/orders/7") is None
    changed = route.match(method="GET", path="/shop/orders/7", query={"view": "full"})
    assert changed is not None and changed.parameters == {"order": "7", "view": "full"}
