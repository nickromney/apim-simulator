"""A call with no backend and no authentication certificate picks its client without building a BackendConfig.

`_backend_tls_client` used to build `BackendConfig(url=...)` for every such call
only to learn that the TLS pool hands back the default client. The shortcut must
give the same client, or the same error, as going through the model.
"""

import itertools

import httpx
import pytest
from fastapi import HTTPException

from app import request_pipeline
from app.certificate_security import TLSClientPool, selected_backend_certificate
from app.config import BackendConfig, GatewayConfig
from app.policy import PolicyRequest
from app.security_governance import enforce_backend_transport
from app.security_settings import SecurityGovernanceConfig


def _through_the_model(client, tls_client_pool, cfg, backend, upstream_url, policy_req):
    """The function as it was before the shortcut."""
    if tls_client_pool is None:
        return client
    selected = backend.model_copy(update={"url": upstream_url}) if backend else BackendConfig(url=upstream_url)
    enforce_backend_transport(cfg, upstream_url, selected)
    try:
        certificate = selected_backend_certificate(selected, policy_req.variables, cfg)
        return tls_client_pool.client_for(selected, client, certificate)
    except (ValueError, OSError) as exc:
        raise HTTPException(500, "Backend TLS credentials could not be loaded") from exc


def _outcome(function, *args):
    try:
        return "client", id(function(*args))
    except HTTPException as exc:
        return "refused", exc.status_code, exc.detail
    except ValueError as exc:  # pydantic's ValidationError for an empty URL
        return "invalid", type(exc).__name__, str(exc)


GOVERNANCE = [
    {},
    {"mode": "audit", "backend_certificate_verification": True},
    {"mode": "deny", "backend_certificate_verification": True},
    {"mode": "deny", "backend_certificate_verification": False},
]
VARIABLES = [
    {},
    {"_authentication_certificate_id": ""},
    {"_authentication_certificate_id": "missing"},
    {"_authentication_certificate_thumbprint": ""},
    {"_authentication_certificate_thumbprint": "ABCDEF"},
    {"_other": "x"},
]
URLS = ["http://backend.test/a", "https://backend.test/a?x=1", "HTTPS://backend.test", "ftp://x", ""]


@pytest.mark.parametrize(("governance", "variables", "url"), list(itertools.product(GOVERNANCE, VARIABLES, URLS)))
def test_direct_url_matches_the_model(governance, variables, url) -> None:
    cfg = GatewayConfig(security_governance=SecurityGovernanceConfig(**governance))
    client = httpx.AsyncClient()
    pool = TLSClientPool(config_provider=lambda: cfg)
    policy_req = PolicyRequest(method="GET", path="/", query={}, headers={}, variables=dict(variables))
    for tls_pool in (pool, None):
        args = (client, tls_pool, cfg, None, url, policy_req)
        assert _outcome(request_pipeline._backend_tls_client, *args) == _outcome(_through_the_model, *args)


def test_the_shortcut_rests_on_these_defaults() -> None:
    plain = BackendConfig(url="https://backend.test")
    assert plain.auth_type == "none"
    assert not plain.client_certificate_thumbprints
    assert (plain.ca_file, plain.crl_file, plain.client_certificate_file) == (None, None, None)
    assert plain.verify_certificate_chain and plain.verify_certificate_name
    assert not plain.allow_simulated_certificate


def test_a_named_backend_still_goes_through_the_pool() -> None:
    cfg = GatewayConfig()
    client = httpx.AsyncClient()
    pool = TLSClientPool(config_provider=lambda: cfg)
    pinned = BackendConfig(url="https://pinned.test", verify_certificate_chain=False)
    policy_req = PolicyRequest(method="GET", path="/", query={}, headers={}, variables={})
    chosen = request_pipeline._backend_tls_client(client, pool, cfg, pinned, "https://pinned.test/x", policy_req)
    assert chosen is not client
    assert chosen is _through_the_model(client, pool, cfg, pinned, "https://pinned.test/x", policy_req)
