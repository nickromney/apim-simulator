"""What each management credential must not be able to do."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from test_control_plane_identity import KEY, token

from app.config import GatewayConfig
from app.main import create_app
from app.secret_storage import encrypt_config

TENANT = {"X-Apim-Tenant-Key": "tenant-key"}
ADMIN = {"X-Apim-Admin-Token": "admin-token"}
SIGNED_ONLY = {"enabled": True, "allow_legacy_tenant_keys": False}
SIGNED_OR_SHARED = {"enabled": True, "allow_legacy_tenant_keys": True}


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch):
    monkeypatch.delenv("APIM_CONFIG_PATH", raising=False)
    monkeypatch.setenv("APIM_CONFIG_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("APIM_CONTROL_PLANE_SIGNING_KEY", KEY)


def _client(**payload: Any) -> TestClient:
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={}))
    return TestClient(
        create_app(config=GatewayConfig.model_validate(payload), http_client=httpx.AsyncClient(transport=transport))
    )


def _bearer(**claims: Any) -> dict[str, str]:
    return {"Authorization": "Bearer " + token(**claims)}


CONTRIBUTOR = {"roles": ["contributor"]}


# --- Tenant keys ---------------------------------------------------------


@pytest.mark.parametrize("enabled, status", [(False, 403), (True, 200)])
def test_tenant_key_works_only_while_tenant_access_is_enabled(enabled: bool, status: int) -> None:
    tenant = {"enabled": enabled, "primary_key": "tenant-key"}
    with _client(control_plane=SIGNED_OR_SHARED, tenant_access=tenant) as client:
        assert client.get("/apim/management/status", headers=TENANT).status_code == status
        written = client.put("/apim/management/tags/t", headers=TENANT, json={"display_name": "T"})
        assert written.status_code == status
        assert client.get("/apim/management/status", headers=_bearer(**CONTRIBUTOR)).status_code == 200


# --- The admin token -----------------------------------------------------


def _admin_config(control_plane: dict[str, Any], **extra: Any) -> dict[str, Any]:
    keys = {"primary": "p", "secondary": "s"}
    return {
        "control_plane": control_plane,
        "admin_token": "admin-token",
        "subscription": {"subscriptions": {"sub": {"id": "sub", "name": "sub", "keys": keys}}},
        **extra,
    }


@pytest.mark.parametrize(
    "control_plane, rotate, read",
    [(SIGNED_ONLY, 404, 401), (SIGNED_OR_SHARED, 200, 200), ({"enabled": False}, 200, 404)],
)
def test_turning_shared_keys_off_turns_off_the_admin_token(
    control_plane: dict[str, Any], rotate: int, read: int
) -> None:
    with _client(**_admin_config(control_plane)) as client:
        assert client.post("/apim/admin/subscriptions/sub/rotate", headers=ADMIN).status_code == rotate
        assert client.get("/apim/management/status", headers=ADMIN).status_code == read


def test_signed_operator_reads_traces_when_the_admin_token_is_off() -> None:
    config = _admin_config(SIGNED_ONLY, trace_enabled=True, trace_allow_unauthenticated=True)
    with _client(**config) as client:
        client.app.state.trace_store["t1"] = {"trace_id": "t1"}
        assert client.get("/apim/trace/t1", headers=ADMIN).status_code == 401
        assert client.get("/apim/trace/t1", headers=_bearer(**CONTRIBUTOR)).status_code == 200


# --- Restoring a backup --------------------------------------------------


def _restore(current: dict[str, Any], backup: dict[str, Any]) -> httpx.Response:
    snapshot = encrypt_config(
        GatewayConfig.model_validate({"control_plane": SIGNED_OR_SHARED, **backup}).model_dump(mode="json"),
        "APIM_CONFIG_ENCRYPTION_KEY",
    )
    with _client(control_plane=SIGNED_OR_SHARED, **current) as client:
        return client.post("/apim/security/restore", headers=_bearer(**CONTRIBUTOR), json=snapshot)


def _tenant(enabled: bool, primary: str | None, secondary: str | None = None) -> dict[str, Any]:
    return {"tenant_access": {"enabled": enabled, "primary_key": primary, "secondary_key": secondary}}


@pytest.mark.parametrize(
    "current, backup, control",
    [
        (_tenant(False, "k"), _tenant(True, "k"), "tenant-access"),
        (_tenant(True, "new"), _tenant(True, "old"), "tenant-access-keys"),
        (_tenant(True, "new"), _tenant(True, "new", "old"), "tenant-access-keys"),
        ({}, {"admin_token": "old"}, "admin-token"),
        ({"admin_token": "new"}, {"admin_token": "old"}, "admin-token"),
    ],
)
def test_restore_refuses_to_revive_a_shared_credential(current: dict, backup: dict, control: str) -> None:
    response = _restore(current, backup)
    assert response.status_code == 409, response.text
    assert control in response.json()["detail"]["controls"]


@pytest.mark.parametrize(
    "current, backup",
    [
        (_tenant(True, "k", "k2"), _tenant(True, "k2", "k")),
        (_tenant(True, "k"), _tenant(False, None)),
        (_tenant(True, "k", "k2"), _tenant(True, "k")),
        ({"admin_token": "a"}, {"admin_token": "a"}),
        ({"admin_token": "a"}, {}),
    ],
)
def test_restore_allows_the_same_or_fewer_shared_credentials(current: dict, backup: dict) -> None:
    response = _restore(current, backup)
    assert response.status_code == 200, response.text


# --- Moving an API between workspaces ------------------------------------

API_BODY = {"name": "mine", "path": "mine", "upstream_base_url": "http://upstream.test", "subscription_required": False}
OPENAPI = json.dumps(
    {
        "openapi": "3.0.1",
        "info": {"title": "mine", "version": "1"},
        "servers": [{"url": "https://upstream.test"}],
        "paths": {"/g": {"get": {"operationId": "g", "responses": {"200": {"description": "ok"}}}}},
    }
)
IMPORT_BODY = {"content_format": "openapi+json", "content_value": OPENAPI, "path": "mine"}
API_WRITES = [("PUT", "", API_BODY), ("POST", "/import", IMPORT_BODY)]
SCOPED = {"apim_grants": [{"role": "contributor", "api_ids": ["mine"]}]}


def _workspace_client(owner: str | None = None, *, with_api: bool = True, **api: Any) -> TestClient:
    operation = {"name": "g", "method": "GET", "url_template": "/g"}
    mine = {**API_BODY, "operations": {"g": operation}, "workspace": owner, **api}
    return _client(
        control_plane=SIGNED_ONLY,
        allow_anonymous=True,
        workspaces={"pay": {"gateways": ["managed"]}, "orders": {"gateways": ["managed"]}},
        named_values={"pay-secret": {"value": "synthetic-pay-secret", "secret": True, "workspace": "pay"}},
        apis={"mine": mine} if with_api else {},
    )


def _owner(client: TestClient) -> str | None:
    return client.app.state.gateway_config.apis["mine"].workspace


@pytest.mark.parametrize("method, suffix, body", API_WRITES)
@pytest.mark.parametrize("before, after", [(None, "pay"), ("orders", "pay"), ("orders", None)])
def test_scoped_operator_cannot_move_an_api(method: str, suffix: str, body: dict, before: Any, after: Any) -> None:
    with _workspace_client(before) as client:
        path = "/apim/management/apis/mine" + suffix
        moved = client.request(method, path, headers=_bearer(**SCOPED), json={**body, "workspace": after})
        assert moved.status_code == 403, moved.text
        assert _owner(client) == before
        # Naming the current owner, or none, is an ordinary edit.
        for same in ({"workspace": before}, {}):
            kept = client.request(method, path, headers=_bearer(**SCOPED), json={**body, **same})
            assert kept.status_code == 200, kept.text
            assert _owner(client) == before
        # A service-wide contributor may move it.
        moved = client.request(method, path, headers=_bearer(**CONTRIBUTOR), json={**body, "workspace": after})
        assert moved.status_code == 200, moved.text
        assert _owner(client) == after


@pytest.mark.parametrize("method, suffix, body", API_WRITES)
def test_scoped_operator_cannot_create_an_api_inside_a_workspace(method: str, suffix: str, body: dict) -> None:
    with _workspace_client(with_api=False) as client:
        path = "/apim/management/apis/mine" + suffix
        created = client.request(method, path, headers=_bearer(**SCOPED), json={**body, "workspace": "pay"})
        assert created.status_code == 403, created.text
        assert "mine" not in client.app.state.gateway_config.apis


def test_workspace_operator_cannot_move_its_api_out() -> None:
    grants = {"apim_grants": [{"role": "contributor", "workspace_id": "orders"}]}
    with _workspace_client("orders") as client:
        body = {**API_BODY, "workspace": None}
        assert client.put("/apim/management/apis/mine", headers=_bearer(**grants), json=body).status_code == 403
        assert _owner(client) == "orders"


@pytest.mark.parametrize("promote", ["revision", "release"])
@pytest.mark.parametrize("before, after", [(None, "pay"), ("orders", "pay"), ("orders", None)])
def test_a_revision_never_moves_its_api(promote: str, before: Any, after: Any) -> None:
    with _workspace_client(before) as client:
        base, headers = "/apim/management/apis/mine", _bearer(**SCOPED)
        revision = {"is_current": promote == "revision", "definition": {"workspace": after}}
        saved = client.put(base + "/revisions/2", headers=headers, json=revision)
        assert saved.status_code == 200, saved.text
        if promote == "release":
            released = client.put(base + "/releases/r", headers=headers, json={"revision": "2"})
            assert released.status_code == 200, released.text
        assert _owner(client) == before


def test_promoting_a_revision_saved_under_another_workspace_keeps_the_owner() -> None:
    definition = {**API_BODY, "workspace": "pay"}
    revisions = {"2": {"revision": "2", "is_online": True, "definition": definition}}
    with _workspace_client("orders", revisions=revisions) as client:
        released = client.put(
            "/apim/management/apis/mine/releases/r", headers=_bearer(**SCOPED), json={"revision": "2"}
        )
        assert released.status_code == 200, released.text
        assert _owner(client) == "orders"
