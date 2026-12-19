"""Restore reports the configuration it published, not the snapshot it was given."""

from __future__ import annotations

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from test_control_plane_identity import KEY, token

from app.config import ApiConfig, GatewayConfig, OperationConfig
from app.control_plane import ControlPlaneConfig
from app.main import create_app
from app.secret_storage import SecretStorageConfig, encrypt_config


def test_restore_reports_the_routes_it_published(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APIM_CONFIG_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("APIM_CONTROL_PLANE_SIGNING_KEY", KEY)
    cfg = GatewayConfig(
        allow_anonymous=True,
        control_plane=ControlPlaneConfig(enabled=True),
        secret_storage=SecretStorageConfig(enabled=True),
    )
    snapshot_cfg = GatewayConfig(
        apis={
            "a": ApiConfig(
                name="A",
                path="a",
                upstream_base_url="https://backend.example.test",
                operations={"get": OperationConfig(name="Get", url_template="/x")},
            )
        },
        control_plane=ControlPlaneConfig(enabled=True),
        secret_storage=SecretStorageConfig(enabled=True),
    )
    dump = snapshot_cfg.model_dump(mode="json")
    stale = snapshot_cfg.materialize_routes()[0].model_dump(mode="json")
    dump["routes"] = [stale, {**stale, "name": "stale-1"}, {**stale, "name": "stale-2"}]
    snapshot = encrypt_config(dump, "APIM_CONFIG_ENCRYPTION_KEY")
    headers = {"Authorization": "Bearer " + token(roles=["contributor"])}
    with TestClient(create_app(config=cfg)) as client:
        response = client.post("/apim/security/restore", headers=headers, json=snapshot)
        assert response.status_code == 200
        live = client.app.state.gateway_config
        assert len(live.routes) == 1  # publishing rebuilt the routes from the API
        assert response.json() == {"status": "restored", "apis": 1, "routes": len(live.routes)}
