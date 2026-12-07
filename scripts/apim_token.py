"""Fetch a management bearer token from a local gateway, as a client-credentials client would from Entra ID.

Import it from a script (`sys.path.insert(0, ROOT)` then `from scripts.apim_token import management_headers`).
Nothing is fetched at import time; the first call asks the gateway and later calls reuse the token until it nears expiry.
"""

from __future__ import annotations

import os
import time

import httpx

TOKEN_PATH = "/apim/oauth2/v2.0/token"
DEFAULT_CLIENT_ID = "local-dev-client"
DEFAULT_CLIENT_SECRET = "local-dev-client-secret"  # the demo client in every example config

_cache: dict[tuple[str, str, str], tuple[str, float]] = {}


def fetch_token(base_url: str, client_id: str | None = None, client_secret: str | None = None) -> str:
    """Return an access token for `client_id`, from APIM_CLIENT_ID and APIM_CLIENT_SECRET when not given."""
    client_id = client_id or os.environ.get("APIM_CLIENT_ID", DEFAULT_CLIENT_ID)
    client_secret = client_secret or os.environ.get("APIM_CLIENT_SECRET", DEFAULT_CLIENT_SECRET)
    base_url = base_url.rstrip("/")
    key = (base_url, client_id, client_secret)
    cached = _cache.get(key)
    if cached and cached[1] > time.monotonic():
        return cached[0]
    response = httpx.post(
        base_url + TOKEN_PATH,
        data={"grant_type": "client_credentials", "client_id": client_id, "client_secret": client_secret},
        timeout=30.0,
    )
    response.raise_for_status()
    body = response.json()
    token = str(body["access_token"])
    _cache[key] = (token, time.monotonic() + max(int(body.get("expires_in", 60)) - 30, 0))
    return token


def management_headers(base_url: str, client_id: str | None = None, client_secret: str | None = None) -> dict[str, str]:
    """The Authorization header for management calls to the gateway at `base_url`."""
    return {"Authorization": "Bearer " + fetch_token(base_url, client_id, client_secret)}


def client_headers(client: httpx.Client) -> dict[str, str]:
    """Management headers for an `httpx.Client` whose base_url is the gateway; none for a live-Azure stand-in."""
    if getattr(client, "is_azure", False):
        return {}
    return management_headers(str(client.base_url))
