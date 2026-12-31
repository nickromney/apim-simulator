"""The policies that authenticate the gateway to a backend.

authentication-basic, authentication-managed-identity and
authentication-certificate, with their parsers. The policies that authenticate
a caller to the gateway are in `app.policy_jwt` and `app.policy_certificates`.
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from xml.etree.ElementTree import Element

from fastapi import HTTPException

from app.config import GatewayConfig
from app.policy_model import PolicyNode, PolicyRequest, PolicyRuntime, ResponseSpec
from app.policy_values import (
    _record_step,
    _record_variable_write,
    _required_attr,
    _static_policy_name,
    render_policy_value,
)


def issue_local_managed_identity_token(
    resource: str, client_id: str | None = None, *, config: GatewayConfig | None = None
) -> str:
    """Issue a granted signed local token, or the explicit demo adapter token."""
    if config is not None and config.workload_identity.mode != "demo":
        from app.workload_identity import issue_workload_token

        try:
            return issue_workload_token(config.workload_identity, resource, client_id)
        except (ValueError, OSError) as exc:
            raise HTTPException(500, "Managed identity token acquisition failed") from exc
    payload = json.dumps(
        {"resource": resource, "client_id": client_id or "system-assigned"},
        separators=(",", ":"),
    ).encode("utf-8")
    encoded = base64.urlsafe_b64encode(payload).rstrip(b"=").decode("ascii")
    return f"local-apim-mi.{encoded}"


@dataclass(frozen=True)
class AuthenticationBasic(PolicyNode):
    username: str
    password: str

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        username = render_policy_value(self.username, req, runtime)
        password = render_policy_value(self.password, req, runtime)
        credentials = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
        req.headers["authorization"] = f"Basic {credentials}"
        _record_step(runtime, "authentication-basic", {"header": "authorization"})
        return None


@dataclass(frozen=True)
class AuthenticationManagedIdentity(PolicyNode):
    resource: str
    client_id: str | None = None
    output_token_variable_name: str | None = None
    ignore_error: bool = False

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        resource = render_policy_value(self.resource, req, runtime)
        if not resource:
            if self.output_token_variable_name:
                req.policy_variables[self.output_token_variable_name] = None
            if self.ignore_error:
                return None
            raise HTTPException(status_code=500, detail="authentication-managed-identity token acquisition failed")

        try:
            token = issue_local_managed_identity_token(
                resource, self.client_id, config=runtime.gateway_config if runtime else None
            )
        except HTTPException:
            if self.ignore_error:
                return None
            raise
        req.headers["authorization"] = f"Bearer {token}"
        if self.output_token_variable_name:
            req.policy_variables[self.output_token_variable_name] = token
            _record_variable_write(runtime, self.output_token_variable_name, token, "authentication-managed-identity")
        _record_step(runtime, "authentication-managed-identity", {"resource": resource})
        return None


@dataclass(frozen=True)
class AuthenticationCertificate(PolicyNode):
    thumbprint: str | None = None
    certificate_id: str | None = None
    body: str | None = None
    password: str | None = None

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        config = runtime.gateway_config if runtime else None
        if config is not None and not config.allow_simulated_certificate_authentication:
            from app.certificate_security import select_certificate

            thumbprint = render_policy_value(self.thumbprint, req, runtime) if self.thumbprint else None
            certificate_id = render_policy_value(self.certificate_id, req, runtime) if self.certificate_id else None
            try:
                select_certificate(config, certificate_id=certificate_id, thumbprint=thumbprint)
            except (ValueError, OSError) as exc:
                raise HTTPException(500, "Authentication certificate is not configured") from exc
            if certificate_id:
                req.variables["_authentication_certificate_id"] = certificate_id
            else:
                req.variables["_authentication_certificate_thumbprint"] = thumbprint
            return None
        if self.thumbprint is not None:
            req.headers["x-apim-authentication-certificate-thumbprint"] = render_policy_value(
                self.thumbprint, req, runtime
            )
        elif self.certificate_id is not None:
            req.headers["x-apim-authentication-certificate-id"] = render_policy_value(self.certificate_id, req, runtime)
        else:
            req.headers["x-apim-authentication-certificate"] = "present"
        _record_step(runtime, "authentication-certificate", {"configured": True})
        return None


def _parse_authentication_basic(el: Element) -> AuthenticationBasic:
    return AuthenticationBasic(
        username=_required_attr(el, "username", "authentication-basic"),
        password=_required_attr(el, "password", "authentication-basic"),
    )


def _parse_authentication_managed_identity(el: Element) -> AuthenticationManagedIdentity:
    resource = _required_attr(el, "resource", "authentication-managed-identity")
    client_id = _static_policy_name(el, "client-id", "authentication-managed-identity")
    output_name = _static_policy_name(el, "output-token-variable-name", "authentication-managed-identity")
    ignore_error = str(el.attrib.get("ignore-error") or "false").lower()
    if ignore_error not in {"true", "false"}:
        raise HTTPException(
            status_code=500, detail="authentication-managed-identity ignore-error must be true or false"
        )
    return AuthenticationManagedIdentity(
        resource=resource,
        client_id=client_id,
        output_token_variable_name=output_name,
        ignore_error=ignore_error == "true",
    )


def _parse_authentication_certificate(el: Element) -> AuthenticationCertificate:
    thumbprint = el.attrib.get("thumbprint")
    certificate_id = el.attrib.get("certificate-id")
    body = el.attrib.get("body")
    if not thumbprint and not certificate_id and not body:
        raise HTTPException(
            status_code=500,
            detail="authentication-certificate requires thumbprint, certificate-id, or body",
        )
    return AuthenticationCertificate(
        thumbprint=thumbprint,
        certificate_id=certificate_id,
        body=body,
        password=el.attrib.get("password"),
    )
