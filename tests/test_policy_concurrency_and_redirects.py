"""limit-concurrency and redirect-content-urls, as a live APIM answered them on 2026-12-11.

The recorded calls are not replayed from a fixture: limit-concurrency needs
calls in flight at once, and the redirect bodies held the real backend address
inside base64 query values. The texts here are the recorded ones with the
backend written as 192.0.2.10:8080.
"""

from __future__ import annotations

import asyncio
import json
import threading
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.config import GatewayConfig
from app.main import create_app
from app.policy import parse_policies_xml

BACKEND = "http://192.0.2.10:8080"
GATEWAY = "https://apim-example.azure-api.net"
# The API's on-error dump, as the recording's API policy had it.
API_POLICY = (
    "<policies><inbound /><backend><forward-request /></backend><outbound /><on-error>"
    '<set-body>@(new JObject(new JProperty("Source", context.LastError.Source), '
    'new JProperty("Reason", context.LastError.Reason), new JProperty("Message", context.LastError.Message), '
    'new JProperty("Section", context.LastError.Section), new JProperty("Status", context.Response.StatusCode))'
    ".ToString())</set-body></on-error></policies>"
)


def _operation_policy(*, inbound: str = "", backend: str = "<base />", outbound: str = "") -> str:
    return (
        f"<policies><inbound><base />{inbound}</inbound><backend>{backend}</backend>"
        f"<outbound><base />{outbound}</outbound><on-error><base /></on-error></policies>"
    )


def _gateway(operation_policy: str, handler) -> TestClient:
    config = GatewayConfig.model_validate(
        {
            "allow_anonymous": True,
            "apis": {
                "sim": {
                    "name": "sim",
                    "path": "sim-expr",
                    "upstream_base_url": BACKEND,
                    "subscription_required": False,
                    "policies_xml": API_POLICY,
                    "operations": {
                        method.lower(): {
                            "name": method.lower(),
                            "method": method,
                            "url_template": "/op/*",
                            "policies_xml": operation_policy,
                        }
                        for method in ("GET", "POST")
                    },
                }
            },
        }
    )
    transport = httpx.MockTransport(handler)
    return TestClient(
        create_app(config=config, http_client=httpx.AsyncClient(transport=transport)),
        base_url=GATEWAY,
    )


def _text_backend(text: str, content_type: str = "text/html", **headers: str):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": content_type, **headers}, content=text.encode())

    return handler


# limit-concurrency


def test_calls_past_max_count_are_refused_at_once_and_a_later_call_passes() -> None:
    """max-count 2, five calls in flight: two reached the backend, three got 429 straight away."""
    release = threading.Event()
    arrived: list[str] = []

    async def backend(request: httpx.Request) -> httpx.Response:
        arrived.append(request.url.path)
        for _ in range(300):
            if release.is_set():
                break
            await asyncio.sleep(0.01)
        return httpx.Response(200, json={"ok": True})

    policy = _operation_policy(
        backend='<limit-concurrency key="@(&quot;lc_basic&quot;)" max-count="2"><forward-request /></limit-concurrency>'
    )
    with _gateway(policy, backend) as client, ThreadPoolExecutor(max_workers=5) as pool:
        held = [pool.submit(client.get, "/sim-expr/op/echo") for _ in range(2)]
        for _ in range(500):
            if len(arrived) >= 2:
                break
            threading.Event().wait(0.01)
        assert len(arrived) == 2, "two calls should be at the backend"
        refused = [pool.submit(client.get, "/sim-expr/op/echo").result(timeout=5) for _ in range(3)]
        release.set()
        passed = [future.result(timeout=5) for future in held]
        after = client.get("/sim-expr/op/echo")

    assert [response.status_code for response in passed] == [200, 200]
    assert {response.status_code for response in refused} == {429}
    assert json.loads(refused[0].text) == {
        "Source": "limit-concurrency",
        "Reason": "ConcurrencyLimitTimedOut",
        "Message": "Failed to enter concurrency limited section",
        "Section": "backend",
        "Status": 429,
    }
    assert after.status_code == 200
    assert len(arrived) == 3


def test_a_slot_is_freed_when_the_backend_cannot_be_reached() -> None:
    calls = 0

    def backend(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(200)

    policy = _operation_policy(
        backend='<limit-concurrency key="k" max-count="1"><forward-request /></limit-concurrency>'
    )
    with _gateway(policy, backend) as client:
        failed = client.get("/sim-expr/op/echo")
        second = client.get("/sim-expr/op/echo")

    assert failed.status_code != 200
    assert second.status_code == 200


def test_limit_concurrency_around_other_policies_runs_them_and_lets_go() -> None:
    """A live gateway accepted a set-header inside limit-concurrency in inbound and answered normally."""
    seen: list[str | None] = []

    def backend(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("x"))
        return httpx.Response(200)

    policy = _operation_policy(
        inbound=(
            '<limit-concurrency key="k" max-count="1">'
            '<set-header name="X" exists-action="override"><value>1</value></set-header>'
            "</limit-concurrency>"
        )
    )
    with _gateway(policy, backend) as client:
        statuses = [client.get("/sim-expr/op/echo").status_code for _ in range(2)]

    assert statuses == [200, 200]
    assert seen == ["1", "1"]


def test_max_count_zero_is_refused_as_a_live_service_refused_it() -> None:
    xml = _operation_policy(inbound='<limit-concurrency key="k" max-count="0"><forward-request /></limit-concurrency>')
    with pytest.raises(HTTPException) as refused:
        parse_policies_xml(xml)
    assert refused.value.detail == (
        "Error in element 'limit-concurrency': The field max-count must be between 1 and 2147483647."
    )


# redirect-content-urls

_RECORDED_BODY = (
    f'see {BACKEND}/rcu_out/x and <a href="{BACKEND}/rcu_out/y?q=1">link</a> https://192.0.2.10:8443/rcu_out/z '
    f"and http://example.com/rcu_out/w and {BACKEND}/other and {BACKEND}"
)
_RECORDED_REPLY = (
    f'see {GATEWAY}/sim-expr/rcu_out/x and <a href="{GATEWAY}/sim-expr/rcu_out/y?q=1">link</a> '
    f"https://192.0.2.10:8443/rcu_out/z and http://example.com/rcu_out/w and {GATEWAY}/sim-expr/other "
    f"and {GATEWAY}/sim-expr"
)


@pytest.mark.parametrize("content_type", ["text/html", "application/json", "text/plain", "application/xml"])
def test_outbound_points_backend_links_at_the_gateway(content_type: str) -> None:
    policy = _operation_policy(outbound="<redirect-content-urls />")
    with _gateway(policy, _text_backend(_RECORDED_BODY, content_type)) as client:
        response = client.get("/sim-expr/op/echo")

    assert response.text == _RECORDED_REPLY
    assert response.headers["content-type"] == content_type


def test_outbound_leaves_json_escaped_links_and_headers_alone() -> None:
    body = '{"u":"http:\\/\\/192.0.2.10:8080\\/rcu_out\\/e","v":"' + BACKEND + '/rcu_out/v"}'
    backend = _text_backend(body, "application/json", location=f"{BACKEND}/rcu_out/loc?a=1")
    with _gateway(_operation_policy(outbound="<redirect-content-urls />"), backend) as client:
        response = client.get("/sim-expr/op/echo", follow_redirects=False)

    assert response.text == '{"u":"http:\\/\\/192.0.2.10:8080\\/rcu_out\\/e","v":"' + GATEWAY + '/sim-expr/rcu_out/v"}'
    assert response.headers["location"] == f"{BACKEND}/rcu_out/loc?a=1"


def test_inbound_points_gateway_links_at_the_backend() -> None:
    received: list[bytes] = []

    def backend(request: httpx.Request) -> httpx.Response:
        received.append(request.content)
        return httpx.Response(200)

    with _gateway(_operation_policy(inbound="<redirect-content-urls />"), backend) as client:
        client.post(
            "/sim-expr/op/echo",
            content=f"url {GATEWAY}/sim-expr/rcu_in/z and {BACKEND}/rcu_in/b",
            headers={"content-type": "text/plain"},
        )

    assert received == [f"url {BACKEND}/rcu_in/z and {BACKEND}/rcu_in/b".encode()]


def test_redirect_content_urls_is_refused_in_the_backend_section() -> None:
    with pytest.raises(HTTPException):
        parse_policies_xml(_operation_policy(backend="<redirect-content-urls />"))
