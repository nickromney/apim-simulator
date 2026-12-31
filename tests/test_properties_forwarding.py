"""Properties of what the gateway sends to a backend and back to a caller.

Each test names the commit that fixed the bug it generalises.
"""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from management_auth import OPERATOR
from starlette.requests import Request

from app.backend_pool import backend_health_entry
from app.config import GatewayConfig, RouteConfig
from app.control_plane import ControlPlaneConfig
from app.gateway_errors import gateway_error_body
from app.main import create_app
from app.policy import MultiValueMap, PolicyRequest, PolicyRuntime, apply_inbound_async, parse_policies_xml
from app.proxy import HOP_BY_HOP_HEADERS, build_upstream_headers, filter_response_headers
from app.security import AuthContext

# One app serves every example of a test; only the request and the backend's answer vary.
_HTTP = settings(max_examples=40, deadline=None, suppress_health_check=[HealthCheck.too_slow])

_TOKEN = st.text(alphabet="abcdefXYZ0123456789", min_size=1, max_size=8)
_PRIVATE_NAMES = st.lists(_TOKEN.map(lambda token: f"x-private-{token}"), min_size=1, max_size=4, unique_by=str.lower)
_VALUE = st.text(alphabet="abcXYZ019 -_.", min_size=1, max_size=12).map(str.strip).filter(bool)


def _mixed_case(draw: st.DrawFn, name: str) -> str:
    return "".join(char.upper() if draw(st.booleans()) else char.lower() for char in name)


def _config(policy: str | None = None, **overrides: Any) -> GatewayConfig:
    values: dict[str, Any] = {
        "allow_anonymous": True,
        "routes": [
            RouteConfig(
                name="forwarding",
                path_prefix="/api",
                upstream_base_url="http://backend.example:8080",
                policies_xml=policy,
            )
        ],
        "proxy_streaming": False,
    }
    values.update(overrides)
    return GatewayConfig(**values)


class _Backend:
    """A backend whose answer a test sets per example, recording what it was sent."""

    def __init__(self) -> None:
        self.seen: list[httpx.Request] = []
        self.answer: Any = lambda request: httpx.Response(200)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        return self.answer(request)


def _serve(config: GatewayConfig) -> Iterator[tuple[_Backend, TestClient]]:
    backend = _Backend()
    http_client = httpx.AsyncClient(transport=httpx.MockTransport(backend))
    with TestClient(create_app(config=config, http_client=http_client), raise_server_exceptions=False) as client:
        yield backend, client


@pytest.fixture(scope="module")
def forwarding() -> Iterator[tuple[_Backend, TestClient]]:
    yield from _serve(_config())


@pytest.fixture(scope="module")
def replaying() -> Iterator[tuple[_Backend, TestClient]]:
    yield from _serve(_config(control_plane=ControlPlaneConfig(enabled=True)))


@pytest.fixture(scope="module")
def replacing_body() -> Iterator[tuple[_Backend, TestClient]]:
    yield from _serve(
        _config(
            "<policies><inbound><set-body>"
            '@(context.Request.Headers.GetValueOrDefault("x-new-body", ""))'
            "</set-body></inbound><backend><forward-request /></backend></policies>"
        )
    )


# --- bdd8462: headers named by Connection were forwarded ---------------------------


@given(st.data())
def test_no_hop_by_hop_header_survives_response_filtering(data: st.DataObject) -> None:
    named = data.draw(_PRIVATE_NAMES)
    kept = data.draw(st.dictionaries(_TOKEN.map(lambda token: f"x-kept-{token}"), _VALUE, max_size=4))
    standard = data.draw(
        st.lists(st.sampled_from(sorted(HOP_BY_HOP_HEADERS - {"connection"})), max_size=3, unique=True)
    )
    separator = data.draw(st.sampled_from([",", ", ", " ,  "]))

    headers = {_mixed_case(data.draw, name): "secret" for name in [*named, *standard]}
    headers.update(kept)
    headers[_mixed_case(data.draw, "connection")] = separator.join(_mixed_case(data.draw, name) for name in named)

    assert filter_response_headers(headers) == kept


@_HTTP
@given(st.data())
def test_a_header_named_by_connection_reaches_the_backend_but_not_the_caller(
    forwarding: tuple[_Backend, TestClient], data: st.DataObject
) -> None:
    backend, client = forwarding
    from_client = data.draw(_PRIVATE_NAMES)
    from_backend = data.draw(_PRIVATE_NAMES)
    visible = data.draw(_VALUE)
    backend_connection = ", ".join(_mixed_case(data.draw, name) for name in from_backend)
    backend.seen.clear()
    backend.answer = lambda request: httpx.Response(
        200,
        headers=[
            ("connection", backend_connection),
            *[(name, "secret") for name in from_backend],
            ("x-visible", visible),
        ],
    )

    response = client.get(
        "/api/resource",
        headers=[
            ("connection", ", ".join(["keep-alive", *(_mixed_case(data.draw, name) for name in from_client)])),
            *[(name, "secret") for name in from_client],
            ("x-visible", visible),
        ],
    )

    assert response.status_code == 200
    sent = backend.seen[0].headers
    # A live gateway forwarded a header the caller named in Connection (2026-12-11).
    assert all(name in sent for name in from_client)
    assert not [name for name in from_backend if name in response.headers]
    assert sent["x-visible"] == visible
    assert response.headers["x-visible"] == visible


# --- 167e89d: the backend was not told the client address --------------------------

_ADDRESS = st.ip_addresses(v=4).map(str)


@given(st.lists(_ADDRESS, max_size=3), _ADDRESS)
def test_the_client_address_is_appended_to_x_forwarded_for(earlier_hops: list[str], client: str) -> None:
    headers = [(b"x-forwarded-for", ", ".join(earlier_hops).encode())] if earlier_hops else []
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api",
            "raw_path": b"/api",
            "query_string": b"",
            "headers": headers,
            "client": (client, 43120),
            "server": ("client.example", 80),
            "scheme": "http",
        }
    )

    upstream = build_upstream_headers(request, AuthContext(claims={}, subscription=None, subscription_products=[]))

    assert upstream["x-forwarded-for"] == ", ".join([*earlier_hops, client])


# --- bdd8462: a replay body that is not base64 was decoded leniently ----------------


def _is_strict_base64(text: str) -> bool:
    try:
        base64.b64decode(text, validate=True)
    except ValueError:
        return False
    return True


@_HTTP
@given(st.text(alphabet="ABCabc019+/=!*- ", min_size=1, max_size=12).filter(lambda text: not _is_strict_base64(text)))
def test_a_replay_body_that_is_not_base64_is_refused(replaying: tuple[_Backend, TestClient], body: str) -> None:
    backend, client = replaying
    backend.seen.clear()

    replay = client.post(
        "/apim/management/replay",
        headers=OPERATOR,
        json={"method": "POST", "path": "/api/resource", "body_base64": body},
    )

    assert replay.status_code == 400
    assert replay.json()["detail"] == "Invalid base64 replay body"
    assert backend.seen == []


@_HTTP
@given(st.binary(max_size=64))
def test_a_base64_replay_body_reaches_the_backend_unchanged(
    replaying: tuple[_Backend, TestClient], body: bytes
) -> None:
    backend, client = replaying
    backend.seen.clear()
    backend.answer = lambda request: httpx.Response(200)

    replay = client.post(
        "/apim/management/replay",
        headers=OPERATOR,
        json={"method": "POST", "path": "/api/resource", "body_base64": base64.b64encode(body).decode()},
    )

    assert replay.status_code == 200
    assert backend.seen[0].content == body


# --- bdd8462: a send-request header leaked into the parent's expression context -----


@_HTTP
@given(_TOKEN.map(lambda token: f"x-callout-{token}"), _VALUE, _VALUE)
def test_a_callout_header_does_not_change_the_request_it_was_sent_from(name: str, original: str, callout: str) -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers[name])
        return httpx.Response(200)

    document = parse_policies_xml(
        '<policies><inbound><send-request mode="new" response-variable-name="r">'
        "<set-url>https://example.test</set-url><set-method>GET</set-method>"
        f'<set-header name="{name}" exists-action="override"><value>{callout}</value></set-header>'
        '</send-request><set-variable name="after" '
        f"value='@(context.Request.Headers.GetValueOrDefault(&quot;{name}&quot;, &quot;&quot;))' />"
        "</inbound></policies>"
    )
    request = PolicyRequest(
        method="POST",
        path="/api/test",
        query={},
        headers={name: original},
        variables={"_request_headers": MultiValueMap({name: original})},
        body=b"request-body",
    )
    runtime = PolicyRuntime(
        gateway_config=GatewayConfig(allow_anonymous=True),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    asyncio.run(apply_inbound_async([document], request, runtime))

    assert seen == [callout]
    assert request.headers[name] == original
    assert request.policy_variables["after"] == original


# --- AGENTS.md: a transformed body was forwarded with the incoming Content-Length ---


@_HTTP
@given(st.binary(max_size=64), st.text(alphabet="abcdefghij 0123456789", max_size=40).map(str.strip))
def test_a_replaced_body_is_forwarded_with_its_own_length(
    replacing_body: tuple[_Backend, TestClient], original: bytes, replacement: str
) -> None:
    backend, client = replacing_body
    backend.seen.clear()
    backend.answer = lambda request: httpx.Response(200)

    response = client.post("/api/resource", content=original, headers={"x-new-body": replacement})

    assert response.status_code == 200
    sent = backend.seen[0]
    assert sent.content == replacement.encode()
    assert int(sent.headers.get("content-length", "0")) == len(replacement.encode())


@_HTTP
@given(st.binary(max_size=64), st.binary(max_size=64))
def test_bodies_cross_the_gateway_with_their_own_length(
    forwarding: tuple[_Backend, TestClient], request_body: bytes, response_body: bytes
) -> None:
    backend, client = forwarding
    backend.seen.clear()
    backend.answer = lambda request: httpx.Response(200, content=response_body)

    response = client.post("/api/resource", content=request_body)

    sent = backend.seen[0]
    assert sent.content == request_body
    assert int(sent.headers.get("content-length", "0")) == len(request_body)
    assert response.content == response_body
    assert int(response.headers["content-length"]) == len(response_body)


# --- 167e89d: an unreachable backend answered 502 -----------------------------------


@_HTTP
@given(
    st.sampled_from([httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout, httpx.RemoteProtocolError]),
    st.sampled_from(["GET", "POST", "PUT", "DELETE"]),
)
def test_a_backend_that_cannot_be_reached_is_a_500_in_apims_envelope(
    forwarding: tuple[_Backend, TestClient], failure: type[Exception], method: str
) -> None:
    backend, client = forwarding

    def fail(request: httpx.Request) -> httpx.Response:
        raise failure("backend down", request=request)

    backend.answer = fail

    response = client.request(method, "/api/resource")

    assert response.status_code == 500
    assert response.json()["statusCode"] == 500


# --- 87d0363: error bodies were compact, and HEAD carried the GET length ------------


@given(st.integers(400, 599), st.text(max_size=60), st.dictionaries(st.sampled_from(["activityId", "source"]), _VALUE))
def test_an_error_body_pads_its_braces_and_parses_to_what_it_was_given(
    status: int, message: str, extra: dict[str, str]
) -> None:
    body = gateway_error_body(status, message, **extra).decode()

    assert body.startswith('{ "statusCode": ') and body.endswith(" }")
    assert json.loads(body) == {"statusCode": status, "message": message, **extra}
    assert list(json.loads(body)) == ["statusCode", "message", *extra]


@_HTTP
@given(st.lists(_TOKEN, min_size=1, max_size=3).map("/".join))
def test_a_refused_head_request_has_no_body_and_a_get_has_the_envelope(
    forwarding: tuple[_Backend, TestClient], path: str
) -> None:
    backend, client = forwarding
    head = client.head(f"/nowhere/{path}")
    get = client.get(f"/nowhere/{path}")

    assert head.status_code == get.status_code == 404
    assert head.headers["content-length"] == "0"
    assert get.content == gateway_error_body(404, get.json()["message"])


# --- 923cb90: a repaired health entry was returned without being stored --------------

_GARBAGE = st.one_of(st.none(), st.integers(), st.text(max_size=3), st.lists(st.integers(), max_size=2))


@given(st.dictionaries(_TOKEN, _GARBAGE, max_size=3), _TOKEN, st.one_of(st.just("absent"), _GARBAGE))
def test_the_health_entry_handed_out_is_the_one_stored(health: dict[str, Any], backend_id: str, existing: Any) -> None:
    if existing != "absent":
        health[backend_id] = existing

    entry = backend_health_entry(health, backend_id)
    entry["failures"] = ["marked"]

    assert health[backend_id] is entry
    assert backend_health_entry(health, backend_id)["failures"] == ["marked"]
