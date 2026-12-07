"""Local signed operator and portal identities with explicit, scoped permissions.

HS256 uses a laboratory issuer key: from the environment, or generated when the
process starts if the config has local clients. This is a local identity
provider contract; issuer verification and administrator claims model the local
sign-in boundary.
"""

from __future__ import annotations

import os
import secrets
import time
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import parse_qs

import jwt
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

Role = Literal["reader", "operator", "contributor", "content-editor"]
Permission = Literal["read", "write", "operate", "debug", "content-read", "content-write", "sensitive-read"]


class SignedIdentityConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = False
    issuer: str = "https://local-issuer.example.test"
    audience: str = "apim-management"
    signing_key_env: str = "APIM_CONTROL_PLANE_SIGNING_KEY"


class PortalIdentityConfig(SignedIdentityConfig):
    audience: str = "apim-portal"
    signing_key_env: str = "APIM_PORTAL_SIGNING_KEY"
    allow_legacy_user_header: bool = False


def _default_administrator_roles() -> list[Role]:
    return ["contributor", "operator"]


class ScopedGrant(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["reader", "operator", "contributor"]
    api_ids: list[str] = Field(default_factory=list)
    workspace_id: str | None = None

    @model_validator(mode="after")
    def scoped(self) -> ScopedGrant:
        if not self.api_ids and not self.workspace_id:
            raise ValueError("A grant needs API IDs or a workspace ID")
        return self


class LocalClientConfig(BaseModel):
    """An application that may exchange its secret for a token, as with Entra ID client credentials."""

    model_config = ConfigDict(extra="forbid")
    secret: str = Field(min_length=1)
    roles: list[Role] = Field(default_factory=list)
    grants: list[ScopedGrant] = Field(default_factory=list)


class ControlPlaneConfig(SignedIdentityConfig):
    require_mfa: bool = False
    require_compliant_device: bool = False
    administrator_roles: list[Role] = Field(default_factory=_default_administrator_roles)
    workspace_apis: dict[str, list[str]] = Field(default_factory=dict)
    local_clients: dict[str, LocalClientConfig] = Field(default_factory=dict)
    token_lifetime_seconds: int = Field(default=3600, ge=60, le=86400)


@dataclass(frozen=True)
class ManagementActor:
    subject: str
    roles: frozenset[str]
    grants: tuple[ScopedGrant, ...]
    authentication: str = "signed-jwt"

    def audit_record(self) -> dict[str, Any]:
        return {"subject": self.subject, "roles": sorted(self.roles), "authentication": self.authentication}


# Signs local clients' tokens when no key is set, so that no key is ever published.
_PROCESS_SIGNING_KEY = secrets.token_urlsafe(48)


def _signing_key(config: SignedIdentityConfig) -> str:
    key = os.environ.get(config.signing_key_env, "")
    if not key and isinstance(config, ControlPlaneConfig) and config.local_clients:
        return _PROCESS_SIGNING_KEY
    if len(key.encode()) < 32:
        raise HTTPException(status_code=503, detail="Local identity signing key is not configured")
    return key


def decode_identity(request: Request, config: SignedIdentityConfig) -> dict[str, Any]:
    authorization = request.headers.get("authorization", "")
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token or len(token) > 16384:
        raise HTTPException(status_code=401, detail="A signed bearer token is required")
    key = _signing_key(config)
    try:
        claims = jwt.decode(
            token,
            key,
            algorithms=["HS256"],
            issuer=config.issuer,
            audience=config.audience,
            options={"require": ["exp", "iat", "sub", "iss", "aud"]},
        )
        if not isinstance(claims["sub"], str) or not claims["sub"].strip() or len(claims["sub"]) > 256:
            raise jwt.InvalidTokenError("Invalid subject")
        return claims
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=401, detail="Invalid or expired identity token") from None


def _actor(claims: dict[str, Any]) -> ManagementActor:
    roles = claims.get("roles", [])
    grants = claims.get("apim_grants", [])
    if not isinstance(roles, list) or not all(isinstance(role, str) for role in roles):
        raise HTTPException(status_code=403, detail="Invalid operator roles")
    if not isinstance(grants, list) or len(grants) > 100:
        raise HTTPException(status_code=403, detail="Invalid operator grants")
    try:
        parsed = tuple(ScopedGrant.model_validate(grant) for grant in grants)
    except ValidationError:
        raise HTTPException(status_code=403, detail="Invalid operator grants") from None
    return ManagementActor(claims["sub"], frozenset(roles), parsed)


def _require_administrator_claims(claims: dict[str, Any], actor: ManagementActor, config: ControlPlaneConfig) -> None:
    roles = actor.roles | {grant.role for grant in actor.grants}
    if not roles.intersection(config.administrator_roles):
        return
    amr = claims.get("amr", [])
    if config.require_mfa and (not isinstance(amr, list) or "mfa" not in amr):
        raise HTTPException(status_code=403, detail="Administrator MFA is required")
    if config.require_compliant_device and claims.get("device_compliant") is not True:
        raise HTTPException(status_code=403, detail="A compliant administrator device is required")


def request_permission(request: Request) -> Permission:
    path = request.scope["path"].lower()
    read = request.method in {"GET", "HEAD"}
    if path == "/apim/portal/editor" or path.startswith("/apim/portal/editor/"):
        return "content-read" if read else "content-write"
    if path.startswith("/apim/trace/") or _is_debug_resource(path):
        return "debug"
    if _is_sensitive_resource(path):
        return "sensitive-read" if read else "write"
    if path == "/apim/reload":
        return "operate"
    return "read" if read else "write"


def _management_parts(path: str) -> list[str]:
    prefix = "/apim/management/"
    return path.removeprefix(prefix).split("/") if path.startswith(prefix) else []


def _is_debug_resource(path: str) -> bool:
    parts = _management_parts(path)
    if not parts:
        return False
    return parts[0] in {"traces", "replay"} or (
        len(parts) == 3 and parts[0] == "gateways" and parts[2] in {"listtrace", "listdebugcredentials"}
    )


def _is_sensitive_resource(path: str) -> bool:
    parts = _management_parts(path)
    return bool(parts and parts[0] in {"subscriptions", "summary"})


def request_api_id(request: Request) -> str | None:
    # The router consumes the decoded ASGI path. URL parsing can reinterpret
    # characters such as ? and # in an API ID as URL delimiters.
    path = request.scope["path"]
    parts = path.split("/")[1:]
    if parts[:3] == ["apim", "management", "apis"] and len(parts) > 3:
        return parts[3]
    api_prefix = "/apim/management/policies/api/"
    operation_prefix = "/apim/management/policies/operation/"
    if path.startswith(api_prefix):
        return path[len(api_prefix) :]
    if path.startswith(operation_prefix):
        return path[len(operation_prefix) :].partition(":")[0]
    return None


_ROLE_PERMISSIONS = {
    "reader": {"read"},
    "operator": {"read", "operate", "debug"},
    "contributor": {"read", "write", "operate", "debug", "content-read", "content-write", "sensitive-read"},
    "content-editor": {"content-read", "content-write"},
}


def _grant_matches(grant: ScopedGrant, api_id: str, config: ControlPlaneConfig) -> bool:
    workspace_ids = config.workspace_apis.get(grant.workspace_id, []) if grant.workspace_id else None
    # Both constraints intersect when present; an API list cannot expand a workspace.
    return (not grant.api_ids or api_id in grant.api_ids) and (workspace_ids is None or api_id in workspace_ids)


def api_visible_in_collection(grants: tuple[ScopedGrant, ...] | None, api_id: str, config: ControlPlaneConfig) -> bool:
    return grants is None or any(_grant_matches(grant, api_id, config) for grant in grants)


def authorize_operator(
    request: Request,
    config: ControlPlaneConfig,
    *,
    permission: Permission | None = None,
    api_id: str | None = None,
    api_collection: bool = False,
    global_only: bool = False,
) -> tuple[ScopedGrant, ...] | None:
    claims = decode_identity(request, config)
    actor = _actor(claims)
    _require_administrator_claims(claims, actor, config)
    request.state.management_actor = actor.audit_record()
    required = permission or request_permission(request)
    if any(required in _ROLE_PERMISSIONS.get(role, set()) for role in actor.roles):
        return None
    if global_only:
        raise HTTPException(status_code=403, detail="Operator does not have permission for this resource")

    grants = tuple(grant for grant in actor.grants if required in _ROLE_PERMISSIONS[grant.role])
    if api_collection and required == "read":
        if grants:
            return grants
    else:
        target = api_id or request_api_id(request)
        if target and any(_grant_matches(grant, target, config) for grant in grants):
            return None
    raise HTTPException(status_code=403, detail="Operator does not have permission for this resource")


TOKEN_PATH = "/apim/oauth2/v2.0/token"
_NO_STORE = {"Cache-Control": "no-store"}


def _token_error(status: int, error: str, description: str) -> JSONResponse:
    return JSONResponse({"error": error, "error_description": description}, status_code=status, headers=_NO_STORE)


async def _token_form(request: Request) -> dict[str, str] | None:
    raw = bytearray()
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > 8192:
            return None
    try:
        fields = parse_qs(raw.decode(), keep_blank_values=True, max_num_fields=20)
    except ValueError:
        return None
    return {name: values[0] for name, values in fields.items() if len(values) == 1}


def build_token_router() -> APIRouter:
    """Stands in for Entra ID's token endpoint, for the clients named in the config."""
    router = APIRouter()

    @router.post(TOKEN_PATH)
    async def issue_token(request: Request) -> JSONResponse:
        config: ControlPlaneConfig = request.app.state.gateway_config.control_plane
        if not config.enabled or not config.local_clients:
            raise HTTPException(status_code=404, detail="Not found")
        form = await _token_form(request)
        if form is None:
            return _token_error(400, "invalid_request", "Send a form-encoded token request")
        if form.get("grant_type") != "client_credentials":
            return _token_error(400, "unsupported_grant_type", "Set grant_type to client_credentials")
        client_id = form.get("client_id", "")
        client = config.local_clients.get(client_id)
        expected = client.secret if client else _PROCESS_SIGNING_KEY
        matches = secrets.compare_digest(form.get("client_secret", "").encode(), expected.encode())
        if client is None or not matches:
            return _token_error(401, "invalid_client", "The client ID or secret is wrong")
        now = int(time.time())
        token = jwt.encode(
            {
                "iss": config.issuer,
                "aud": config.audience,
                "sub": client_id,
                "iat": now,
                "exp": now + config.token_lifetime_seconds,
                "roles": client.roles,
                "apim_grants": [grant.model_dump(exclude_none=True) for grant in client.grants],
            },
            _signing_key(config),
            algorithm="HS256",
        )
        return JSONResponse(
            {"token_type": "Bearer", "expires_in": config.token_lifetime_seconds, "access_token": token},
            headers=_NO_STORE,
        )

    return router
