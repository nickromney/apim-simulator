"""What each management credential must not be able to do."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from test_control_plane_identity import KEY, token

from app.config import GatewayConfig, load_config
from app.main import create_app
from app.secret_storage import encrypt_config

SIGNED_ONLY = {"enabled": True}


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


CONTRIBUTOR = {"roles": ["contributor"]}


def _bearer(**claims: Any) -> dict[str, str]:
    return {"Authorization": "Bearer " + token(**claims)}


CONTRIBUTOR = {"roles": ["contributor"]}


# --- Getting a token -----------------------------------------------------

TOKEN = "/apim/oauth2/v2.0/token"
FORM = {"grant_type": "client_credentials", "client_id": "demo", "client_secret": "demo-secret"}


def _client_config(**client: Any) -> dict[str, Any]:
    return {"control_plane": {"enabled": True, "local_clients": {"demo": {"secret": "demo-secret", **client}}}}


def _issued(client: TestClient, **changes: str) -> dict[str, str]:
    response = client.post(TOKEN, data={**FORM, **changes})
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["token_type"] == "Bearer" and response.json()["expires_in"] == 3600
    return {"Authorization": "Bearer " + response.json()["access_token"]}


@pytest.mark.parametrize("signing_key", [KEY, None])
def test_a_client_secret_buys_a_token_that_works(monkeypatch, signing_key: str | None) -> None:
    if signing_key is None:
        monkeypatch.delenv("APIM_CONTROL_PLANE_SIGNING_KEY")
    with _client(**_client_config(roles=["contributor"])) as client:
        headers = _issued(client)
        assert client.get("/apim/management/status", headers=headers).status_code == 200
        assert client.put("/apim/management/tags/t", headers=headers, json={"display_name": "T"}).status_code == 200


def test_a_token_carries_only_its_clients_role_and_grants() -> None:
    with _client(**_client_config(roles=["reader"])) as client:
        headers = _issued(client)
        assert client.get("/apim/management/status", headers=headers).status_code == 200
        assert client.put("/apim/management/tags/t", headers=headers, json={"display_name": "T"}).status_code == 403
    grants = [{"role": "contributor", "api_ids": ["mine"]}]
    with _client(**_client_config(grants=grants)) as client:
        headers = _issued(client)
        assert client.get("/apim/management/status", headers=headers).status_code == 403
        assert client.put("/apim/management/apis/mine", headers=headers, json=API_BODY).status_code == 200


@pytest.mark.parametrize(
    "changes, status, error",
    [
        ({"client_secret": "wrong"}, 401, "invalid_client"),
        ({"client_secret": ""}, 401, "invalid_client"),
        ({"client_id": "other"}, 401, "invalid_client"),
        ({"grant_type": "password"}, 400, "unsupported_grant_type"),
        ({"padding": "x" * 9000}, 400, "invalid_request"),
    ],
)
def test_a_bad_token_request_is_refused(changes: dict[str, str], status: int, error: str) -> None:
    with _client(**_client_config(roles=["contributor"])) as client:
        response = client.post(TOKEN, data={**FORM, **changes})
        assert (response.status_code, response.json()["error"]) == (status, error)
        assert "access_token" not in response.text


@pytest.mark.parametrize(
    "control_plane", [{"enabled": True}, {"enabled": False, "local_clients": {"demo": {"secret": "demo-secret"}}}]
)
def test_no_token_without_a_client_or_with_management_off(control_plane: dict[str, Any]) -> None:
    with _client(control_plane=control_plane) as client:
        assert client.post(TOKEN, data=FORM).status_code == 404


def test_a_gateway_without_clients_still_needs_a_signing_key(monkeypatch) -> None:
    monkeypatch.delenv("APIM_CONTROL_PLANE_SIGNING_KEY")
    with _client(control_plane=SIGNED_ONLY) as client:
        assert client.get("/apim/management/status", headers=_bearer(**CONTRIBUTOR)).status_code == 503


def test_a_client_token_does_not_meet_an_mfa_requirement() -> None:
    config = _client_config(roles=["contributor"])
    config["control_plane"]["require_mfa"] = True
    with _client(**config) as client:
        assert client.get("/apim/management/status", headers=_issued(client)).status_code == 403


def test_removing_a_client_stops_new_tokens() -> None:
    with _client(**_client_config(roles=["contributor"])) as client:
        client.app.state.gateway_config.control_plane.local_clients.clear()
        assert client.post(TOKEN, data=FORM).status_code == 404


def test_environment_client_turns_management_on(monkeypatch) -> None:
    monkeypatch.setenv("APIM_CLIENT_ID", "demo")
    monkeypatch.setenv("APIM_CLIENT_SECRET", "demo-secret")
    with TestClient(create_app(config=load_config())) as client:
        assert client.get("/apim/management/status", headers=_issued(client)).status_code == 200


# --- Restoring a backup --------------------------------------------------


def _restore(current: dict[str, Any], backup: dict[str, Any]) -> httpx.Response:
    snapshot = encrypt_config(
        GatewayConfig.model_validate(_client_config(**backup)).model_dump(mode="json"), "APIM_CONFIG_ENCRYPTION_KEY"
    )
    with _client(**_client_config(**current)) as client:
        return client.post("/apim/security/restore", headers=_bearer(**CONTRIBUTOR), json=snapshot)


@pytest.mark.parametrize("backup", [{"secret": "old"}, {"roles": ["contributor"]}])
def test_restore_refuses_to_revive_a_client_credential(backup: dict[str, Any]) -> None:
    response = _restore({"roles": ["reader"]}, {"roles": ["reader"], **backup})
    assert response.status_code == 409, response.text
    assert "operator-local-clients" in response.json()["detail"]["controls"]


def test_restore_allows_the_same_clients() -> None:
    assert _restore({"roles": ["reader"]}, {"roles": ["reader"]}).status_code == 200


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
