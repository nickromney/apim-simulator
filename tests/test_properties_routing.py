"""Properties of operation matching and rewrite-uri.

Each test names the commit that fixed the bug it generalises.
"""

from __future__ import annotations

from collections.abc import Iterator

import httpx
import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from app.config import ApiConfig, GatewayConfig, OperationConfig
from app.main import create_app
from app.urls import http_url

_HTTP = settings(max_examples=40, deadline=None, suppress_health_check=[HealthCheck.too_slow])
_SLOW = settings(max_examples=25, deadline=None, suppress_health_check=[HealthCheck.too_slow])

_LITERALS = ["a", "b", "me"]
_SEGMENT_VALUE = st.text(alphabet="abcxyz0189-_.~", min_size=1, max_size=6).filter(lambda text: text.strip(".") != "")


def _echo(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"host": request.url.host, "url": str(request.url)})


def _client(config: GatewayConfig) -> TestClient:
    http_client = httpx.AsyncClient(transport=httpx.MockTransport(_echo))
    return TestClient(create_app(config=config, http_client=http_client), raise_server_exceptions=False)


# --- 167e89d: operations matched by path prefix, not by URL template ----------------
#
# A template is a tuple of segments; None stands for a {parameter}. Of the
# templates that fit, the one with a literal at the leftmost segment where they
# differ answers.

_Template = tuple[str | None, ...]
_TEMPLATES = st.lists(
    st.lists(st.one_of(st.none(), st.sampled_from(_LITERALS)), min_size=1, max_size=3).map(tuple),
    min_size=1,
    max_size=5,
    unique=True,
)


def _fits(template: _Template, path: list[str]) -> bool:
    return len(template) == len(path) and all(
        expected is None or expected == actual.lower() for expected, actual in zip(template, path, strict=True)
    )


def _routing_config(templates: list[_Template]) -> GatewayConfig:
    operations = {
        f"op{index}": OperationConfig(
            name=f"op{index}",
            method="GET",
            url_template="/"
            + "/".join(f"{{p{position}}}" if part is None else part for position, part in enumerate(parts)),
            upstream_base_url=http_url(f"op{index}"),
        )
        for index, parts in enumerate(templates)
    }
    api = ApiConfig(
        subscription_required=False,
        name="Shop",
        path="shop",
        upstream_base_url=http_url("unused"),
        operations=operations,
    )
    return GatewayConfig(allow_anonymous=True, apis={"shop": api})


@_SLOW
@given(_TEMPLATES, st.lists(st.one_of(st.sampled_from(_LITERALS), _SEGMENT_VALUE), min_size=1, max_size=4), st.data())
def test_a_request_reaches_the_operation_whose_template_fits_it(
    templates: list[_Template], path: list[str], data: st.DataObject
) -> None:
    fitting = [index for index, template in enumerate(templates) if _fits(template, path)]
    best = max(fitting, key=lambda index: [part is not None for part in templates[index]], default=None)
    api_suffix = data.draw(st.sampled_from(["shop", "SHOP", "Shop"]))
    trailing = data.draw(st.sampled_from(["", "/"]))
    cased = [data.draw(st.sampled_from([part, part.upper()])) if part in _LITERALS else part for part in path]

    with _client(_routing_config(templates)) as client:
        response = client.get(f"/{api_suffix}/" + "/".join(cased) + trailing)

    if best is None:
        assert response.status_code == 404
    else:
        assert response.json()["host"] == f"op{best}"


@_SLOW
@given(st.lists(st.sampled_from(_LITERALS), min_size=1, max_size=3), st.data())
def test_of_two_templates_that_fit_the_one_with_the_earlier_literal_answers(
    path: list[str], data: st.DataObject
) -> None:
    masks = data.draw(
        st.lists(
            st.lists(st.booleans(), min_size=len(path), max_size=len(path)), min_size=2, max_size=4, unique_by=tuple
        )
    )
    templates: list[_Template] = [
        tuple(part if literal else None for part, literal in zip(path, mask, strict=True)) for mask in masks
    ]
    best = max(range(len(templates)), key=lambda index: masks[index])

    with _client(_routing_config(templates)) as client:
        response = client.get("/shop/" + "/".join(path))

    assert response.json()["host"] == f"op{best}"


@pytest.fixture(scope="module")
def one_parameter() -> Iterator[TestClient]:
    with _client(_routing_config([("items", None)])) as client:
        yield client


@_HTTP
@given(st.lists(_SEGMENT_VALUE, min_size=0, max_size=4))
def test_a_parameter_takes_exactly_one_segment(one_parameter: TestClient, tail: list[str]) -> None:
    response = one_parameter.get("/shop/items/" + "/".join(tail))

    assert response.status_code == (200 if len(tail) == 1 else 404)


@pytest.fixture(scope="module")
def no_operations() -> Iterator[TestClient]:
    api = ApiConfig(
        subscription_required=False, name="Empty", path="empty", upstream_base_url=http_url("unused"), operations={}
    )
    with _client(GatewayConfig(allow_anonymous=True, apis={"empty": api})) as client:
        yield client


@_HTTP
@given(st.lists(_SEGMENT_VALUE, max_size=3), st.sampled_from(["GET", "POST", "DELETE"]))
def test_an_api_with_no_operations_serves_nothing(no_operations: TestClient, path: list[str], method: str) -> None:
    assert no_operations.request(method, "/empty/" + "/".join(path)).status_code == 404


@pytest.fixture(scope="module")
def query_template() -> Iterator[TestClient]:
    operation = OperationConfig(name="Find", method="GET", url_template="/find?term={term}")
    api = ApiConfig(
        subscription_required=False,
        name="Search",
        path="search",
        upstream_base_url=http_url("upstream"),
        operations={"find": operation},
    )
    with _client(GatewayConfig(allow_anonymous=True, apis={"search": api})) as client:
        yield client


_QUERY_NAMES = st.sampled_from(["term", "page", "sort", "q"])


@_HTTP
@given(st.dictionaries(_QUERY_NAMES, _SEGMENT_VALUE, max_size=3))
def test_an_operation_with_a_query_template_needs_that_parameter(
    query_template: TestClient, query: dict[str, str]
) -> None:
    response = query_template.get("/search/find", params=query)

    assert response.status_code == (200 if "term" in query else 404)


# --- 03fc2c3: rewrite-uri sent its template literally and always copied the query ----


def _rewrite_client(copy_unmatched: str | None) -> TestClient:
    attribute = "" if copy_unmatched is None else f' copy-unmatched-params="{copy_unmatched}"'
    policy = (
        f"<policies><inbound><rewrite-uri template='/v2/{{kind}}/x/{{id}}?selected={{filter}}'{attribute} /></inbound>"
        "<backend><forward-request /></backend><outbound /><on-error /></policies>"
    )
    operation = OperationConfig(
        name="Item", method="GET", url_template="/items/{id}/{kind}?filter={filter}", policies_xml=policy
    )
    api = ApiConfig(
        subscription_required=False,
        name="Store",
        path="api",
        upstream_base_url=http_url("upstream/base"),
        operations={"item": operation},
    )
    return _client(GatewayConfig(allow_anonymous=True, apis={"store": api}))


@pytest.fixture(scope="module")
def rewriting() -> Iterator[dict[str | None, TestClient]]:
    clients = {setting: _rewrite_client(setting) for setting in (None, "true", "false")}
    for client in clients.values():
        client.__enter__()
    yield clients
    for client in clients.values():
        client.__exit__(None, None, None)


_PLAIN = st.text(alphabet="abcxyz0189", min_size=1, max_size=6)


@_HTTP
@given(
    _PLAIN,
    _PLAIN,
    _PLAIN,
    st.dictionaries(st.sampled_from(["extra", "page", "sort"]), _PLAIN, max_size=3),
    st.sampled_from([None, "true", "false"]),
)
def test_rewrite_uri_fills_its_template_and_copies_only_unbound_parameters(
    rewriting: dict[str | None, TestClient],
    item: str,
    kind: str,
    selected: str,
    unmatched: dict[str, str],
    copy_unmatched: str | None,
) -> None:
    response = rewriting[copy_unmatched].get(f"/api/items/{item}/{kind}", params={"filter": selected, **unmatched})

    assert response.status_code == 200
    sent = httpx.URL(response.json()["url"])
    assert sent.host == "upstream"
    assert sent.path == f"/base/v2/{kind}/x/{item}"
    expected = {"selected": selected} | ({} if copy_unmatched == "false" else unmatched)
    assert dict(sent.params) == expected
