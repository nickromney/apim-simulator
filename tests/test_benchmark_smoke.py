"""The benchmark harness still runs: each scenario reaches the gateway and gets a 200.

scripts/benchmark_gateway.py once returned HTTP 401 for its versioned-routes
scenario for as long as nobody ran it. These checks are deterministic and make
no timing claims.
"""

from __future__ import annotations

import asyncio
import logging
import sys

import httpx
import pytest
from starlette.requests import Request

import app.proxy as proxy
from app.main import create_app
from scripts import benchmark_varying_gateway
from scripts.benchmark_gateway import _gateway_config, _request_details

ROUTES = 10


def _drive(scenario: str, urls: list[str] | None = None) -> tuple[list[httpx.Response], list[httpx.Request], tuple]:
    """Send requests the way `_measure` does; `urls` replaces the scenario's URL for each request."""
    cfg = _gateway_config(scenario, ROUTES)
    method, url, payload, headers = _request_details(scenario, ROUTES)
    upstream: list[httpx.Request] = []

    def backend(request: httpx.Request) -> httpx.Response:
        upstream.append(request)
        return httpx.Response(200, content=request.content, headers={"content-type": "application/json"})

    async def run() -> list[httpx.Response]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(backend)) as backend_client:
            app = create_app(config=cfg, http_client=backend_client)
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://gateway.test"
                ) as client:
                    return [
                        await client.request(method, each, content=payload, headers=headers)
                        for each in urls or [url, url]
                    ]

    return asyncio.run(run()), upstream, (cfg, method, url, payload, headers)


@pytest.mark.parametrize("scenario", ["passthrough", "expressions"])
def test_single_route_scenarios_echo_the_payload(scenario: str) -> None:
    responses, upstream, (_, _, _, payload, _) = _drive(scenario)
    assert [response.status_code for response in responses] == [200, 200]
    assert [response.content for response in responses] == [payload, payload]
    assert [request.url.path for request in upstream] == ["/echo", "/echo"]


def test_the_expressions_scenario_runs_its_policy() -> None:
    responses, upstream, _ = _drive("expressions")
    assert [request.headers["X-Client-Label"] for request in upstream] == ["DEMO", "DEMO"]
    assert [response.headers["X-Page"] for response in responses] == ["2", "2"]


def test_versioned_routes_reach_the_last_v2_operation_with_each_id() -> None:
    ids = [7, 1234, 42]
    template = _request_details("versioned-routes", ROUTES)[1]
    urls = [template.replace("/42?", f"/{number}?", 1) for number in ids]
    responses, upstream, (cfg, method, _, _, headers) = _drive("versioned-routes", urls)
    assert [response.status_code for response in responses] == [200] * len(ids)
    # The upstream path names the operation (resource-4 is the last of five per version) and the ID.
    assert [request.url.path for request in upstream] == [f"/resource-{ROUTES // 2 - 1}/{number}" for number in ids]
    assert [request.url.query for request in upstream] == [b"expand=details"] * len(ids)

    # And the route table agrees on which route was selected.
    for number, url in zip(ids, urls, strict=True):
        path, _, query = url.partition("?")
        scope = {
            "type": "http",
            "method": method,
            "path": path,
            "query_string": query.encode(),
            "headers": [(key.lower().encode(), value.encode()) for key, value in headers.items()],
            "server": ("gateway.test", 80),
            "scheme": "http",
        }
        resolved = proxy.resolve_route(cfg, Request(scope))
        assert resolved is not None
        assert resolved.api_version == "v2"
        assert resolved.route.operation_id == f"resource-{ROUTES // 2 - 1}"
        assert resolved.matched_parameters["id"] == str(number)


def test_the_varying_wrapper_substitutes_ids_and_restores_the_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run in-process: it ends in `asyncio.run`, so only the logging switch and argv need restoring."""
    original = httpx.AsyncClient.request
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr(
        sys,
        "argv",
        ["benchmark_varying_gateway.py", "--scenario", "versioned-routes", "--routes", "10", "--requests", "25"],
    )
    try:
        # The wrapper asserts internally that more than 20 IDs were substituted.
        benchmark_varying_gateway.main()
    finally:
        logging.disable(logging.NOTSET)
    assert httpx.AsyncClient.request is original
