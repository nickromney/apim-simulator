"""Errors returned by the public gateway path."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import cast

from fastapi import HTTPException, Request
from fastapi.responses import Response

from app.config import GatewayConfig, RouteConfig

# The troubleshooting article shows APIM's caller-visible response with "an
# API"; the error-handling table currently says "this API". Match the observed
# response documented here: https://learn.microsoft.com/en-us/troubleshoot/azure/api-mgmt/availability/unauthorized-errors-invoke-apis
MISSING_SUBSCRIPTION_KEY_MESSAGE = "Access denied due to missing subscription key. Make sure to include subscription key when making requests to an API."
INVALID_SUBSCRIPTION_KEY_MESSAGE = (
    "Access denied due to invalid subscription key. Make sure to provide a valid key for an active subscription."
)
DEFAULT_SUBSCRIPTION_HEADER_NAME = "Ocp-Apim-Subscription-Key"


class GatewayError(HTTPException):
    """An error raised while serving an API caller through the gateway."""

    @classmethod
    def from_http_exception(cls, exc: HTTPException) -> GatewayError:
        return cls(status_code=exc.status_code, message=str(exc.detail), headers=exc.headers)

    def __init__(self, *, status_code: int, message: str, headers: Mapping[str, str] | None = None):
        super().__init__(status_code=status_code, detail=message, headers=headers)


def gateway_error_body(status_code: int, message: str, **extra: str) -> bytes:
    """Serialize APIM's error envelope byte for byte.

    A live gateway pads the braces: ``{ "statusCode": 404, "message": "..." }``
    (observed on a Developer-tier service, 2026-12-04).
    """
    fields = {"statusCode": status_code, "message": message, **extra}
    members = ", ".join(f"{json.dumps(name)}: {json.dumps(value)}" for name, value in fields.items())
    return f"{{ {members} }}".encode()


async def gateway_error_handler(request: Request, exc: Exception) -> Response:
    """Render the APIM gateway envelope without affecting other routers."""
    # Registered for GatewayError only; Starlette types handlers as taking Exception.
    exc = cast(GatewayError, exc)
    # A live gateway answers HEAD with Content-Length: 0, not the length of the
    # body it would have sent for GET.
    body = b"" if request.method == "HEAD" else gateway_error_body(exc.status_code, str(exc.detail))
    return Response(content=body, status_code=exc.status_code, headers=exc.headers, media_type="application/json")


def query_value_any_case(request: Request, name: str) -> str | None:
    """The first value of a query parameter whose name matches in any case.

    A live gateway took `Subscription-Key` and `SUBSCRIPTION-KEY` for
    `subscription-key` (2026-12-11).
    """
    wanted = name.casefold()
    return next((value for key, value in request.query_params.multi_items() if key.casefold() == wanted), None)


def _has_bearer_key(request: Request, route: RouteConfig | None) -> bool:
    if route is None or not route.subscription_key_bearer:
        return False
    scheme, _, value = request.headers.get("authorization", "").partition(" ")
    return scheme.lower() == "bearer" and bool(value.strip())


def subscription_key_headers(request: Request, config: GatewayConfig, route: RouteConfig | None) -> dict[str, str]:
    """Build APIM's subscription-key challenge for one API route."""
    header_names = (
        route.subscription_header_names
        if route and route.subscription_header_names
        else config.subscription.header_names
    )
    header_name = header_names[0] if header_names else DEFAULT_SUBSCRIPTION_HEADER_NAME
    name, kind = header_name, "header"
    if not any(candidate in request.headers for candidate in header_names or [header_name]):
        # A key that came in the query string is challenged as a query key.
        query_names = (
            route.subscription_query_param_names
            if route and route.subscription_query_param_names
            else config.subscription.query_param_names
        )
        sent = next((candidate for candidate in query_names if query_value_any_case(request, candidate)), None)
        if sent is None and query_names and _has_bearer_key(request, route):
            # So is a key sent as a bearer value (a live gateway, 2026-12-11).
            sent = query_names[0]
        if sent:
            name, kind = sent, "query"
    # The realm names the API, not the operation that was called.
    prefix = (route.api_path_prefix or route.path_prefix) if route else None
    path = prefix.rstrip("/") if prefix else request.url.path
    realm_path = path or "/"
    realm = f"{request.url.scheme}://{request.url.netloc}{realm_path}"
    return {"WWW-Authenticate": f'AzureApiManagementKey realm="{realm}",name="{name}",type="{kind}"'}


def subscription_key_error(
    request: Request | None,
    config: GatewayConfig,
    route: RouteConfig | None,
    *,
    missing: bool,
) -> GatewayError:
    """Create APIM's missing/invalid subscription-key error."""
    message = MISSING_SUBSCRIPTION_KEY_MESSAGE if missing else INVALID_SUBSCRIPTION_KEY_MESSAGE
    headers = subscription_key_headers(request, config, route) if request is not None else None
    return GatewayError(status_code=401, message=message, headers=headers)
