"""A management handler's private copy is taken over by the write instead of being copied again.

`persist_or_apply_config` copies what it is given, so a rejected write leaves the caller's object as it was.
A copy made by `private_copy_for_write` is the handler's own and nobody else holds it, so the write takes it
as its staged configuration. These tests hold that to the copying path: the same published configuration and
the same refusals, and no mutable object shared between the live configuration and the published one.
"""

from __future__ import annotations

import gc
import json
from typing import Any

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from management_auth import OPERATOR
from pydantic import BaseModel

import app.management_service as management_service
from app.config import GatewayConfig
from app.control_plane import ControlPlaneConfig
from app.main import create_app
from app.management_service import ManagementService, private_copy_for_write

M = "/apim/management"
POLICY = (
    "<policies><inbound><base /><set-header name='x' exists-action='override'><value>{n}</value></set-header>"
    "</inbound><backend><base /></backend><outbound><base /></outbound><on-error><base /></on-error></policies>"
)


def _dump(value: Any) -> Any:
    """Every attribute of every model, including the ones a model dump leaves out."""
    if isinstance(value, BaseModel):
        return [type(value).__name__, sorted(value.model_fields_set), {k: _dump(v) for k, v in value.__dict__.items()}]
    if isinstance(value, dict):
        return {k: _dump(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_dump(v) for v in value]
    return repr(value)


def _mutable_ids(value: Any) -> set[int]:
    found: set[int] = set()
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, (list, dict, set, BaseModel)):
            if id(item) in found:
                continue
            found.add(id(item))
        if isinstance(item, BaseModel):
            stack.extend(item.__dict__.values())
        elif isinstance(item, list):
            stack.extend(item)
        elif isinstance(item, dict):
            stack.extend(item.values())
    return found


@pytest.fixture
def client() -> Any:
    config = GatewayConfig(control_plane=ControlPlaneConfig(enabled=True), allow_anonymous=True)
    upstream = httpx.AsyncClient(transport=httpx.MockTransport(lambda _request: httpx.Response(200)))
    with TestClient(create_app(config=config, http_client=upstream)) as test_client:
        yield test_client


def _put(client: TestClient, path: str, body: dict[str, Any]) -> httpx.Response:
    return client.put(f"{M}{path}", json=body, headers=OPERATOR)


def _seed(client: TestClient) -> None:
    assert _put(client, "/products/open", {"name": "Open", "require_subscription": False}).status_code == 200
    for n in range(3):
        body = {
            "name": f"API {n}",
            "path": f"svc{n}",
            "upstream_base_url": "http://b.test",
            "policies_xml": POLICY.format(n=n),
        }
        assert _put(client, f"/apis/a{n}", body).status_code == 200
        assert (
            _put(
                client, f"/apis/a{n}/operations/o0", {"name": "O", "method": "GET", "url_template": "/x/{id}"}
            ).status_code
            == 200
        )


def test_a_successful_write_shares_nothing_with_the_configuration_it_replaced(client: TestClient) -> None:
    _seed(client)
    before = client.app.state.gateway_config
    snapshot = _dump(before)
    assert _put(client, "/policies/api/a1", {"xml": POLICY.format(n="changed")}).status_code == 200
    after = client.app.state.gateway_config
    assert after is not before
    assert not _mutable_ids(before) & _mutable_ids(after)
    assert _dump(before) == snapshot  # the write did not touch what it replaced
    # Mutating the published configuration, as the next handler's copy and in-place edits do, leaves the old one alone.
    after.apis["a0"].tags.append("zz")
    after.apis["a0"].operations["o0"].name = "renamed"
    after.routes[0].methods.append("PATCH")
    assert _dump(before) == snapshot


def test_a_rejected_write_leaves_the_live_configuration_untouched(client: TestClient) -> None:
    _seed(client)
    live = client.app.state.gateway_config
    snapshot = _dump(live)
    bad_policy = _put(client, "/policies/api/a1", {"xml": "<policies><inbound></policies>"})
    unknown = _put(
        client,
        "/policies/api/a1",
        {"xml": POLICY.format(n=1).replace("<base />", '<include-fragment fragment-id="gone" />', 1)},
    )
    open_clash = _put(client, "/products/open/apis/a1", {})
    for response in (bad_policy, unknown):
        assert response.status_code == 400
    assert open_clash.status_code in (200, 400)
    if open_clash.status_code == 200:
        live = client.app.state.gateway_config
        snapshot = _dump(live)
    assert client.app.state.gateway_config is live
    assert _dump(live) == snapshot


def test_the_private_copy_is_claimed_once() -> None:
    cfg = GatewayConfig(allow_anonymous=True)
    mine = private_copy_for_write(cfg)
    assert management_service._take_over_private_copy(mine) is True
    assert management_service._take_over_private_copy(mine) is False
    assert management_service._take_over_private_copy(cfg) is False


def test_the_registry_forgets_a_copy_that_is_dropped() -> None:
    gc.collect()
    before = len(management_service._PRIVATE_COPIES)
    dropped = private_copy_for_write(GatewayConfig(allow_anonymous=True))
    assert len(management_service._PRIVATE_COPIES) == before + 1
    del dropped
    gc.collect()
    assert len(management_service._PRIVATE_COPIES) == before


def _service(cfg: GatewayConfig) -> ManagementService:
    from types import SimpleNamespace

    app = SimpleNamespace(state=SimpleNamespace(gateway_config=cfg, oidc_verifiers={}, policy_cache={}))
    return ManagementService(
        app=app,
        serialize_gateway_config=lambda current: json.dumps(current.model_dump(mode="json")),
        build_oidc_verifiers=lambda current: {},
    )


def _config_with_apis() -> GatewayConfig:
    cfg = GatewayConfig.model_validate(
        {
            "allow_anonymous": True,
            "products": {"open": {"name": "Open", "require_subscription": False}},
            "apis": {
                f"a{i}": {
                    "name": f"A{i}",
                    "path": f"svc{i}",
                    "upstream_base_url": "http://b.test",
                    "policies_xml": POLICY.format(n=i),
                    "operations": {"o": {"name": "O", "method": "GET", "url_template": "/x/{id}"}},
                }
                for i in range(3)
            },
        }
    )
    cfg.routes = cfg.materialize_routes()
    return cfg


def _edit(cfg: GatewayConfig, flavour: str) -> None:
    if flavour == "policy":
        cfg.apis["a1"].policies_xml = POLICY.format(n="edited")
    elif flavour == "broken":
        cfg.apis["a1"].policies_xml = "<policies><inbound></policies>"
    elif flavour == "remove_api_with_open_product":
        # The route outlives its API and carries two open products: the check that reads it must still fire.
        cfg.routes[0].products = ["open", "open2"]
        cfg.products["open2"] = cfg.products["open"].model_copy(deep=True)
        del cfg.apis[cfg.routes[0].api_id or ""]
    elif flavour == "hand_written_route":
        cfg.apis.clear()
        cfg.routes[0].policies_xml = POLICY.format(n="route")
    elif flavour == "revision":
        cfg.apis["a2"].revision = "7"


@pytest.mark.parametrize(
    "flavour", ["policy", "broken", "remove_api_with_open_product", "hand_written_route", "revision"]
)
def test_taking_a_private_copy_over_publishes_what_copying_it_would(flavour: str) -> None:
    outcomes = []
    for owned in (False, True):
        live = _config_with_apis()
        service = _service(live)
        cfg = private_copy_for_write(live) if owned else live.model_copy(deep=True)
        _edit(cfg, flavour)
        try:
            published = service.persist_or_apply_config(cfg)
            outcomes.append(("ok", _dump(published), _dump(service.app.state.gateway_config)))
        except HTTPException as exc:
            outcomes.append(("refused", exc.status_code, exc.detail))
    assert outcomes[0] == outcomes[1]


def test_a_copy_that_was_not_made_for_the_write_is_still_copied() -> None:
    live = _config_with_apis()
    service = _service(live)
    mine = live.model_copy(deep=True)
    published = service.persist_or_apply_config(mine)
    assert published is not mine
    assert not _mutable_ids(published) & _mutable_ids(mine)
    # Handing over the live configuration itself must not edit it, as before.
    snapshot = _dump(live)
    published = service.persist_or_apply_config(live)
    assert published is not live
    assert _dump(live) == snapshot
