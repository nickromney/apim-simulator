"""One management router serves every app in the process; each app keeps its own management service.

A router built for each app cost about half of `create_app`. The router now exists once and the one thing
its handlers took from the app, the management service, is bound for the request by a dependency that
reads `request.app.state`. These tests keep two apps in one process apart, through every way a request can
reach a handler: separate tasks (TestClient), one task (ASGI transport) and concurrent threads.
"""

from __future__ import annotations

import asyncio
import threading
from typing import Any

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from management_auth import OPERATOR

import app.main as main_module
import app.management_api as management_api
from app.config import GatewayConfig
from app.main import create_app

POLICY = "<policies><inbound><base /></inbound></policies>"


def _config(tag: str) -> GatewayConfig:
    return GatewayConfig.model_validate(
        {
            "allow_anonymous": True,
            "control_plane": {"enabled": True},
            "apis": {
                f"api-{tag}": {
                    "name": f"api-{tag}",
                    "path": f"p-{tag}",
                    "upstream_base_url": "http://a.test",
                    "operations": {"o": {"name": "o", "url_template": "/o", "policies_xml": POLICY}},
                }
            },
        }
    )


def _api_ids(response: httpx.Response) -> list[str]:
    assert response.status_code == 200, response.text
    return sorted(item["id"] for item in response.json())


def test_every_app_includes_the_same_router_and_builds_none_of_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    first = management_api.shared_management_router()
    built: list[int] = []
    original = management_api.build_management_router

    def counting(**kwargs: Any):
        built.append(1)
        return original(**kwargs)

    monkeypatch.setattr(management_api, "build_management_router", counting)
    apps = [create_app(config=_config(str(i))) for i in range(3)]
    assert built == []
    assert management_api.shared_management_router() is first
    assert all(any(getattr(route, "original_router", None) is first for route in app.router.routes) for app in apps), (
        "an app did not include the shared router"
    )


def test_interleaved_apps_each_answer_from_their_own_configuration() -> None:
    one, two = create_app(config=_config("one")), create_app(config=_config("two"))
    with TestClient(one) as first, TestClient(two) as second:
        for _ in range(3):
            assert _api_ids(first.get("/apim/management/apis", headers=OPERATOR)) == ["api-one"]
            assert _api_ids(second.get("/apim/management/apis", headers=OPERATOR)) == ["api-two"]
        written = first.put(
            "/apim/management/apis/api-new",
            headers=OPERATOR,
            json={"name": "api-new", "path": "new", "upstream_base_url": "http://n.test"},
        )
        assert written.status_code == 200, written.text
        assert _api_ids(first.get("/apim/management/apis", headers=OPERATOR)) == ["api-new", "api-one"]
        assert _api_ids(second.get("/apim/management/apis", headers=OPERATOR)) == ["api-two"]
        assert "api-new" in one.state.gateway_config.apis
        assert "api-new" not in two.state.gateway_config.apis
        # The other app writes too: a service bound for the whole process would send this to the first app.
        written = second.put(
            "/apim/management/apis/api-late",
            headers=OPERATOR,
            json={"name": "api-late", "path": "late", "upstream_base_url": "http://l.test"},
        )
        assert written.status_code == 200, written.text
        assert sorted(two.state.gateway_config.apis) == ["api-late", "api-two"]
        assert sorted(one.state.gateway_config.apis) == ["api-new", "api-one"]
        assert one.state.management_plane is not two.state.management_plane


def test_the_routers_that_are_not_management_routes_are_bound_too() -> None:
    """Email notifications and operation authoring use a plain APIRouter inside the shared one."""
    one, two = create_app(config=_config("one")), create_app(config=_config("two"))
    with TestClient(one) as first, TestClient(two) as second:
        added = first.put("/apim/management/notifications/BCC/recipient-emails/a@example.test", headers=OPERATOR)
        assert added.status_code == 200, added.text
        edited = second.put(
            "/apim/management/apis/api-two/operations/o/mock-response",
            headers=OPERATOR,
            json={"enabled": True, "status_code": 200, "content_type": "application/json"},
        )
        assert edited.status_code == 200, edited.text
        assert "a@example.test" in str(one.state.gateway_config.model_dump(mode="json"))
        assert "a@example.test" not in str(two.state.gateway_config.model_dump(mode="json"))
        assert "mock-response" in two.state.gateway_config.apis["api-two"].operations["o"].policies_xml
        assert "mock-response" not in (one.state.gateway_config.apis["api-one"].operations["o"].policies_xml or "")


def test_two_apps_driven_from_one_task_stay_apart() -> None:
    one, two = create_app(config=_config("one")), create_app(config=_config("two"))

    async def drive() -> list[tuple[str, list[str]]]:
        seen = []
        async with (
            one.router.lifespan_context(one),
            two.router.lifespan_context(two),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=one), base_url="http://t") as first,
            httpx.AsyncClient(transport=httpx.ASGITransport(app=two), base_url="http://t") as second,
        ):
            for _ in range(3):
                for name, client in (("one", first), ("two", second)):
                    seen.append((name, _api_ids(await client.get("/apim/management/apis", headers=OPERATOR))))
        return seen

    assert asyncio.run(drive()) == [("one", ["api-one"]), ("two", ["api-two"])] * 3


def test_concurrent_threads_on_two_apps_stay_apart() -> None:
    one, two = create_app(config=_config("one")), create_app(config=_config("two"))
    seen: dict[str, set[str]] = {}

    def work(name: str, client: TestClient) -> None:
        seen[name] = {str(_api_ids(client.get("/apim/management/apis", headers=OPERATOR))) for _ in range(30)}

    with TestClient(one) as first, TestClient(two) as second:
        threads = [
            threading.Thread(target=work, args=(name, client))
            for name, client in (("one", first), ("two", second), ("one-b", first), ("two-b", second))
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    assert seen == {
        "one": {"['api-one']"},
        "one-b": {"['api-one']"},
        "two": {"['api-two']"},
        "two-b": {"['api-two']"},
    }


def test_a_handler_with_nothing_bound_refuses_as_an_app_with_no_service_did() -> None:
    with pytest.raises(HTTPException) as caught:
        management_api._current_management_plane()
    assert caught.value.status_code == 500
    assert caught.value.detail == "Management service not initialized"


def test_an_app_without_a_management_service_answers_500_not_another_apps_service() -> None:
    app = create_app(config=_config("one"))
    with TestClient(app, raise_server_exceptions=False) as client:
        del app.state.management_plane
        response = client.put("/apim/management/notifications/BCC/recipient-emails/a@example.test", headers=OPERATOR)
    assert response.status_code == 500


def test_the_guard_agrees_with_the_unguarded_scan_for_a_second_app() -> None:
    """The first-segment guard is installed on each app's included routers, not on the shared router."""
    create_app(config=_config("warm"))
    app = create_app(config=_config("second"))
    guarded = [route for route in app.router.routes if "matches" in vars(route)]
    assert len(guarded) >= 10
    shared = management_api.shared_management_router()
    assert "matches" not in vars(shared)
    for route in app.router.routes:
        for method, path in (("GET", "/apim/management/apis"), ("GET", "/apim/health"), ("GET", "/x"), ("PUT", "/")):
            scope = {
                "type": "http",
                "method": method,
                "path": path,
                "root_path": "",
                "headers": [],
                "query_string": b"",
                "app": app,
                "router": app.router,
            }
            assert route.matches(scope) == type(route).matches(route, scope)


def test_the_process_wide_router_is_built_once_under_concurrent_first_use(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(management_api, "_shared_router", None)
    built: list[int] = []
    original = management_api.build_management_router

    def counting(**kwargs: Any):
        built.append(1)
        return original(**kwargs)

    monkeypatch.setattr(management_api, "build_management_router", counting)
    found: list[Any] = []
    threads = [
        threading.Thread(target=lambda: found.append(management_api.shared_management_router())) for _ in range(6)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(built) == 1
    assert len({id(router) for router in found}) == 1
    assert main_module.shared_management_router is management_api.shared_management_router
