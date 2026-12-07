"""The signed operator token that tests use to call the management API."""

from __future__ import annotations

import time
from typing import Any

import jwt

KEY = "synthetic-local-issuer-signing-key-32-bytes"


def token(
    *, audience: str = "apim-management", subject: str = "operator-1", lifetime: int = 7200, **claims: Any
) -> str:
    now = int(time.time())
    payload = {
        "sub": subject,
        "iss": "https://local-issuer.example.test",
        "aud": audience,
        "iat": now,
        "exp": now + lifetime,
        **claims,
    }
    return jwt.encode(payload, KEY, algorithm="HS256")


def bearer(**claims: Any) -> dict[str, str]:
    return {"Authorization": "Bearer " + token(**claims)}


# A service-wide contributor, who has every management permission.
OPERATOR = bearer(roles=["contributor"])
