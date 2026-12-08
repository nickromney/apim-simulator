"""Properties of the management API: declarative writes, secrets and scoped access.

Each test names the commit that fixed the bug it generalises.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any
from urllib.parse import quote, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from management_auth import OPERATOR
from starlette.requests import Request

from app.config import BackendConfig, GatewayConfig
from app.control_plane import ControlPlaneConfig, request_api_id
from app.main import create_app
from app.policy_format import as_azure_returns
from app.resource_secrets import BACKEND_SECRETS, LOGGER_SECRETS, mask_secrets, restore_secrets

_HTTP = settings(max_examples=40, deadline=None, suppress_health_check=[HealthCheck.too_slow])
HEADERS = OPERATOR
MANAGEMENT = "/apim/management"
MASK = "***"
POLICY_XML = (
    '<policies><inbound><base /><set-header name="x-kept" exists-action="override"><value>1</value></set-header>'
    "</inbound><backend><base /></backend><outbound><base /></outbound><on-error><base /></on-error></policies>"
)


def _client(config: dict[str, Any] | None = None) -> TestClient:
    values = {"control_plane": ControlPlaneConfig(enabled=True), **(config or {})}
    upstream = httpx.AsyncClient(transport=httpx.MockTransport(lambda _request: httpx.Response(200)))
    return TestClient(create_app(config=GatewayConfig.model_validate(values), http_client=upstream))


@pytest.fixture(scope="module")
def management() -> Iterator[TestClient]:
    """One app for tests whose examples leave nothing behind, or overwrite what the last one left."""
    with _client() as client:
        yield client


# --- 8867b42: writing a GET body back overwrote stored secrets with the mask ---------

# Every secret starts with "S3" and nothing else does, so a leak is a substring match.
_SECRET = st.text(alphabet="abcdefXYZ0189", min_size=1, max_size=8).map(lambda text: f"S3{text}")
_NAME = st.text(alphabet="abcdefgh", min_size=1, max_size=6)
_SECRET_MAP = st.dictionaries(_NAME, _SECRET, max_size=3)


@st.composite
def _backend_urls(draw: st.DrawFn) -> str:
    user_info = draw(st.one_of(st.just(""), st.tuples(_NAME, _SECRET).map(lambda pair: f"{pair[0]}:{pair[1]}@")))
    query = "&".join(f"{name}={value}" for name, value in draw(st.lists(st.tuples(_NAME, _SECRET), max_size=3)))
    return f"https://{user_info}{draw(_NAME)}.test/{draw(_NAME)}" + (f"?{query}" if query else "")


_BACKENDS = st.fixed_dictionaries(
    {"url": _backend_urls(), "description": _NAME},
    optional={
        "basic_username": _NAME,
        "basic_password": _SECRET,
        "authorization_scheme": st.just("Bearer"),
        "authorization_parameter": _SECRET,
        "header_credentials": _SECRET_MAP,
        "query_credentials": _SECRET_MAP,
    },
)
_LOGGERS = st.fixed_dictionaries(
    {"logger_type": st.just("applicationInsights"), "description": _NAME},
    optional={
        "application_insights": st.fixed_dictionaries(
            {}, optional={"connection_string": _SECRET, "instrumentation_key": _SECRET}
        ),
        "eventhub": st.fixed_dictionaries({"name": _NAME}, optional={"connection_string": _SECRET}),
    },
)
_STORED = st.one_of(st.tuples(st.just(BACKEND_SECRETS), _BACKENDS), st.tuples(st.just(LOGGER_SECRETS), _LOGGERS))


@given(_STORED)
def test_a_masked_resource_shows_no_secret_and_restores_to_what_was_stored(case: tuple[Any, dict[str, Any]]) -> None:
    shape, stored = case

    masked = mask_secrets(shape, stored)

    assert "S3" not in json.dumps(masked)
    restored = restore_secrets(shape, masked, stored)
    assert {**restored, **{field: restored.get(field) or {} for field in shape.maps}} == {
        **stored,
        **{field: stored.get(field) or {} for field in shape.maps},
    }


@given(_BACKENDS, _NAME, _NAME)
def test_an_edit_made_to_a_masked_backend_keeps_every_secret_it_left_masked(
    stored: dict[str, Any], new_host: str, new_description: str
) -> None:
    edited = mask_secrets(BACKEND_SECRETS, stored)
    old_host = urlsplit(stored["url"]).hostname
    edited["url"] = edited["url"].replace(f"{old_host}/", f"{new_host}.example/", 1)
    edited["description"] = new_description

    restored = restore_secrets(BACKEND_SECRETS, edited, stored)

    assert restored["description"] == new_description
    assert restored["url"] == stored["url"].replace(f"{old_host}/", f"{new_host}.example/", 1)
    for field in ("basic_password", "authorization_parameter"):
        assert restored.get(field) == stored.get(field)
    for field in BACKEND_SECRETS.maps:
        assert restored[field] == (stored.get(field) or {})


@given(_STORED)
def test_a_mask_with_nothing_stored_behind_it_is_refused(case: tuple[Any, dict[str, Any]]) -> None:
    shape, stored = case
    masked = mask_secrets(shape, stored)

    if MASK in json.dumps(masked) or quote(MASK, safe="") in json.dumps(masked) or "%2A%2A%2A" in json.dumps(masked):
        with pytest.raises(ValueError, match="no stored value to keep"):
            restore_secrets(shape, masked, None)
    else:
        assert restore_secrets(shape, masked, None) == masked


@_HTTP
@given(_BACKENDS, _SECRET, _SECRET)
def test_reading_a_resource_and_writing_it_back_changes_nothing_stored(
    management: TestClient, backend: dict[str, Any], named_value: str, connection: str
) -> None:
    stored = {
        "backends/b": backend,
        "named-values/nv": {"display_name": "nv", "value": named_value, "secret": True},
        "loggers/eh": {"logger_type": "azureEventHub", "eventhub": {"name": "hub", "connection_string": connection}},
    }
    # Loaded rather than saved: a save refuses the query some of these URLs carry.
    management.app.state.gateway_config.backends["b"] = BackendConfig(**backend)
    for path, body in list(stored.items())[1:]:
        assert management.put(f"{MANAGEMENT}/{path}", headers=HEADERS, json=body).status_code == 200
    before = management.app.state.gateway_config.model_dump(mode="json")

    for path in stored:
        read = management.get(f"{MANAGEMENT}/{path}", headers=HEADERS)
        assert read.status_code == 200, read.text
        assert "S3" not in read.text
        written = management.put(f"{MANAGEMENT}/{path}", headers=HEADERS, json=read.json())
        assert written.status_code == 200, written.text
        assert "S3" not in written.text

    assert management.app.state.gateway_config.model_dump(mode="json") == before


# --- d30a2f4: a PUT of an API reset its policies, operations and product links -------

_API = {"name": "A1", "path": "a1", "upstream_base_url": "http://backend.example"}
_OPTIONAL_API_FIELDS = {
    "api_version": st.one_of(st.none(), st.sampled_from(["v1", "v2"])),
    "protocols": st.sampled_from([["https"], ["http"]]),
}
_API_UPDATES = st.lists(st.fixed_dictionaries({}, optional=_OPTIONAL_API_FIELDS), min_size=1, max_size=3)


@settings(max_examples=10, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(_API_UPDATES)
def test_an_api_put_replaces_the_apis_own_fields_and_keeps_everything_attached_to_it(
    updates: list[dict[str, Any]],
) -> None:
    with _client() as client:

        def put(path: str, body: dict[str, Any]) -> dict[str, Any]:
            response = client.put(f"{MANAGEMENT}/{path}", headers=HEADERS, json=body)
            assert response.status_code == 200, response.text
            return response.json()

        def get(path: str) -> dict[str, Any]:
            response = client.get(f"{MANAGEMENT}/{path}", headers=HEADERS)
            assert response.status_code == 200, response.text
            return response.json()

        put("products/p1", {"name": "P1"})
        defaults = {key: put("apis/a1", _API)[key] for key in _OPTIONAL_API_FIELDS}
        put("products/p1/apis/a1", {})
        put("apis/a1/operations/o1", {"name": "O1", "method": "GET", "url_template": "/items"})
        put("policies/api/a1", {"xml": POLICY_XML})
        put("policies/operation/a1:o1", {"xml": POLICY_XML})

        for update in updates:
            written = put("apis/a1", {**_API, **update})

            # A field left out, or sent as null, reads back as it does on a new API.
            assert {key: written[key] for key in defaults} == {
                key: defaults[key] if update.get(key) is None else update[key] for key in defaults
            }
            assert get("apis/a1") == written
            assert written["products"] == ["p1"]
            assert get("policies/api/a1")["xml"] == as_azure_returns(POLICY_XML)
            assert get("policies/operation/a1:o1")["xml"] == as_azure_returns(POLICY_XML)
            assert get("apis/a1/operations/o1")["url_template"] == "/items"


_RESOURCES = {
    "products/unsaved": {"name": "P1"},
    "apis/unsaved": _API,
    "backends/unsaved": {"url": "http://backend.example"},
    "named-values/unsaved": {"value": "v"},
    "tags/unsaved": {"display_name": "T1"},
}
_UNKNOWN_FIELD = st.text(alphabet="abcdefghijklmnopqrstuvwxyz_", min_size=3, max_size=12).map(lambda name: f"zz_{name}")


@_HTTP
@given(
    st.sampled_from(sorted(_RESOURCES)), _UNKNOWN_FIELD, st.one_of(st.text(max_size=4), st.integers(), st.booleans())
)
def test_a_put_carrying_a_field_the_server_would_not_store_is_refused(
    management: TestClient, path: str, field: str, value: Any
) -> None:
    refused = management.put(f"{MANAGEMENT}/{path}", headers=HEADERS, json={**_RESOURCES[path], field: value})
    created = management.get(f"{MANAGEMENT}/{path}", headers=HEADERS)

    assert refused.status_code == 422
    assert created.status_code == 404


# --- 5e9f2f0: scoped access read the API id from a re-parsed URL ----------------------

# Characters a URL parser treats as delimiters, any of which an API id may hold.
_API_ID = st.text(alphabet="abc019-_.#?&=;%+ @:", min_size=1, max_size=10)


def _management_request(path: str) -> Request:
    scope = {
        "type": "http",
        "method": "GET",
        "path": path,
        "raw_path": quote(path, safe="/").encode(),
        "query_string": b"",
        "headers": [],
        "server": ("apim.test", 80),
        "scheme": "http",
    }
    return Request(scope)


@given(_API_ID, st.sampled_from(["", "/artifacts", "/operations/o1", "/revisions"]))
def test_the_api_id_checked_for_access_is_the_one_in_the_path_whatever_it_contains(api_id: str, tail: str) -> None:
    assert request_api_id(_management_request(f"{MANAGEMENT}/apis/{api_id}{tail}")) == api_id
    assert request_api_id(_management_request(f"{MANAGEMENT}/policies/api/{api_id}")) == api_id


@given(_API_ID.filter(lambda api_id: ":" not in api_id), _NAME)
def test_an_operation_policy_is_checked_against_its_api(api_id: str, operation: str) -> None:
    assert request_api_id(_management_request(f"{MANAGEMENT}/policies/operation/{api_id}:{operation}")) == api_id
