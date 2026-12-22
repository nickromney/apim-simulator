"""What a live APIM checks when a resource is saved or removed.

Each refusal carries Azure's own message, observed on a Developer-tier service
on 2026-12-08; tests/test_live_apim_saves.py holds the cases. The checks run on
management writes only, so a config file that Azure would refuse still loads.
"""

from __future__ import annotations

import hashlib
import re
import secrets
from collections.abc import Callable, Iterable, Mapping
from typing import Any
from urllib.parse import urlsplit

from fastapi import HTTPException, Request, Response
from fastapi.routing import APIRoute
from pydantic import ValidationError

from app.config import ApiConfig, GatewayConfig, OperationConfig, SubscriptionState

PROTOCOLS = ("http", "https", "ws", "wss")


def refuse(message: str) -> HTTPException:
    return HTTPException(status_code=400, detail=message)


# --- values -------------------------------------------------------------------


def _absolute(url: str, schemes: Iterable[str]) -> bool:
    try:
        parts = urlsplit(url)
        return parts.scheme.lower() in schemes and bool(parts.hostname) and not re.search(r"\s", url)
    except ValueError:
        return False


def check_api_values(upstream_base_url: str | None, protocols: list[str] | None) -> None:
    if upstream_base_url and not _absolute(upstream_base_url, PROTOCOLS):
        raise refuse("Invalid value of the Web service URL")
    for protocol in protocols or []:
        if protocol not in PROTOCOLS:
            # Azure names its own .NET type here, so this wording is local.
            raise refuse(f"Unknown protocol '{protocol}'; use http, https, ws or wss")


def check_backend_url(url: str) -> None:
    # A pool has no URL, and a named value in one is only known when it is used.
    if not url or "{{" in url:
        return
    if not _absolute(url, (*PROTOCOLS, "fabric")) or "?" in url:
        raise refuse(
            "Value should represent absolute URL without query strings and have fabric, http, https, ws or wss scheme"
        )


def _breaker_rule_problem(breaker: Any) -> str | None:
    """Azure's refusal of an ARM circuit-breaker rule (2026-12-11), or None.

    Only a rule given in the ARM `rules` shape is checked; the simulator's own
    shape keeps its defaults.
    """
    if breaker is None or breaker.rule_count is None:
        return None
    count_given = "failure_count" in breaker.model_fields_set
    percentage = breaker.failure_percentage
    ranges = breaker.status_code_ranges
    checks = [
        (breaker.rule_count > 1, "Currently, only one rule can be configured for the circuit breaker."),
        (count_given and percentage is not None, _BOTH_LIMITS),
        (not count_given and percentage is None, "Either Failure Count or Failure Percentage should be identified."),
        (percentage is not None and not 0 <= percentage <= 100, "The string must be between 0 and 100. "),
        (not ranges and not breaker.error_reasons, _NO_CONDITION),
        (any(item.min > item.max for item in ranges), _RANGE_ORDER),
        (any(not 200 <= item.min <= 599 for item in ranges), _RANGE_MIN),
        (
            "trip_duration_seconds" not in breaker.model_fields_set,
            "Trip Duration must be specified for CircuitBreaker. ",
        ),
    ]
    return next((message for failed, message in checks if failed), None)


_BOTH_LIMITS = "Only Failure Count or only Failure Percentage should be identified and not both."
_NO_CONDITION = 'Either "Failure Error Reasons" or "Failure Status Codes" must be specified.'
_RANGE_ORDER = "The left bound of the range should be equal or smaller than the right bound. "
_RANGE_MIN = (
    "The string Min Status Code must be a positive integer value. "
    "Status code value should be between 200 and 599 inclusively. "
)


def _pool_problem(cfg: GatewayConfig, body: Any) -> str | None:
    """Azure's refusal of a backend pool (2026-12-11), or None."""
    if body.url:
        return "Url is not supported for backend pool."
    if body.circuit_breaker is not None:
        return "CircuitBreaker is not supported for backend pool."
    if not 1 <= len(body.pool) <= 30:
        return "At least 1 service and at most 30 services should be identified for the backend pool. "
    return next((problem for member in body.pool if (problem := _pool_member_problem(cfg, member))), None)


def _pool_member_problem(cfg: GatewayConfig, member: Any) -> str | None:
    if not 0 <= member.weight <= 100:
        return "The value must be between 0 and 100. "
    other = cfg.backends.get(member.backend_id)
    if other is None:
        return f"Backend Entity '{member.backend_id}' not found."
    if (other.type or "single").casefold() == "pool":
        return (
            f"Backend Entity '{member.backend_id}' is of type \"pool\". "
            "Backend pools cannot be referenced in other backend pools."
        )
    return None


def check_backend(cfg: GatewayConfig, body: Any) -> None:
    """Refuse a backend, pool or circuit-breaker rule as Azure does (tests/test_live_apim_backends.py)."""
    if (body.type or "single").casefold() == "pool":
        problem = _pool_problem(cfg, body)
    elif not body.url:
        problem = "'url' should not be empty."
    else:
        problem = _breaker_rule_problem(body.circuit_breaker)
    if problem is not None:
        raise refuse(problem)


def check_named_value(display_name: str, value: str | None) -> None:
    if not re.fullmatch(r"[A-Za-z0-9._-]+", display_name):
        raise refuse("NamedValue (display name) may contain only letters, digits, periods, dashes and underscores.")
    if value is not None and not 1 <= len(value) <= 4096:
        raise refuse("NamedValue Value should be between 1 and 4096 characters long.")


def check_user(cfg: GatewayConfig, user_id: str, email: str | None, first: str | None, last: str | None) -> None:
    if not email:
        raise refuse("Email is required")
    if not re.fullmatch(r"[^@\s]+@[^@\s]+", email):
        raise refuse("Invalid email format")
    if not first:
        raise refuse("First name is required")
    if not last:
        raise refuse("Last name is required")
    others = (user.email or "" for other_id, user in cfg.users.items() if other_id != user_id)
    if email.casefold() in (other.casefold() for other in others):
        raise refuse("User with specified identity already exists")


# --- duplicates ---------------------------------------------------------------


def check_name_is_free(resources: Mapping[str, Any], resource_id: str, name: str, message: str) -> None:
    """Names are unique whatever their case, within a workspace or within the service."""
    workspace = getattr(resources.get(resource_id), "workspace", None)
    for other_id, other in resources.items():
        if other_id == resource_id or getattr(other, "workspace", None) != workspace:
            continue
        if other.name.casefold() == name.casefold():
            raise refuse(message)


def _path(path: str) -> str:
    return path.strip("/").casefold()


def check_api_path_is_free(cfg: GatewayConfig, api_id: str, api: ApiConfig) -> None:
    """One API per path, except the versions of one version set."""
    for other_id, other in cfg.apis.items():
        if other_id == api_id or other.workspace != api.workspace or _path(other.path) != _path(api.path):
            continue
        if (api.graphql is None) != (other.graphql is None) or api_id == other.source_api_id:
            continue
        if other_id == api.source_api_id:
            continue
        if api.api_version_set is None or api.api_version_set != other.api_version_set:
            raise refuse(
                f"Cannot create API '{api.name}' with the same Path '{other.path}', type 'HTTP' and protocols "
                f"'{', '.join(item.capitalize() for item in other.protocols)}' as API '{other.name}' "
                "unless it's a part of the same version set"
            )
        if api.api_version == other.api_version:
            raise refuse(f"API with specified version '{api.api_version or ''}' already exists")


def _operation_key(operation: OperationConfig) -> tuple[str, str]:
    """Case, parameter names and the query do not tell two operations apart; a trailing slash does."""
    template = operation.url_template.split("?", 1)[0].casefold()
    return operation.method.upper(), re.sub(r"\{[^}]*\}", "{}", template)


def check_operation_is_free(api: ApiConfig, operation_id: str, operation: OperationConfig) -> None:
    for other_id, other in api.operations.items():
        if other_id != operation_id and _operation_key(other) == _operation_key(operation):
            raise refuse("Operation with the same method and URL template already exists")


# --- subscriptions ------------------------------------------------------------


def check_subscription_scope(cfg: GatewayConfig, products: list[str], api_id: str | None) -> None:
    if any(product not in cfg.products for product in products):
        raise refuse("Product not found")
    if api_id is not None and api_id not in cfg.apis:
        raise refuse("API not found")


_S = SubscriptionState
# The states each state can be reached from, and Azure's refusal of the others.
# Azure's wording for expired leaves out suspended, which it nevertheless accepts.
_STATE_SOURCES: dict[SubscriptionState, tuple[set[SubscriptionState], str]] = {
    _S.Active: (
        {_S.Suspended, _S.Submitted, _S.Expired, _S.Cancelled},
        "Only subscription in 'suspended', 'submitted', 'expired', and 'cancelled' state can be set to 'active'",
    ),
    _S.Suspended: (
        {_S.Active, _S.Submitted},
        "Subscription cannot be suspended from the current state. "
        "Only 'active' or 'submitted' subscriptions can be set to 'suspended'",
    ),
    _S.Submitted: (
        {_S.Rejected},
        "Subscription cannot be set to 'submitted' from the current state. "
        "Only 'rejected' subscriptions can be set to 'submitted'",
    ),
    _S.Rejected: ({_S.Submitted}, "Operation is not allowed in the current subscription state"),
    _S.Cancelled: (
        {_S.Active, _S.Suspended, _S.Submitted},
        "Subscription cannot be set to 'cancelled' from the current state. "
        "Only 'active', 'suspended', and 'submitted' subscriptions can be set to 'cancelled'",
    ),
    _S.Expired: (
        {_S.Active, _S.Suspended},
        "Subscription cannot be set to 'expired' from the current state. "
        "Only subscription in 'active' state can be set to 'expired'",
    ),
}


def check_subscription_state(before: SubscriptionState, after: SubscriptionState) -> None:
    sources, message = _STATE_SOURCES[after]
    if before != after and before not in sources:
        raise refuse(message)


# --- missing resources and ETags ----------------------------------------------


class ResourceNotFound(HTTPException):
    """A resource that is not there: 404 to read or change, and already done to delete."""

    def __init__(self, detail: str) -> None:
        super().__init__(status_code=404, detail=detail)


_BASE = "/apim/management"
# The resources that carry an ETag, by route.
_TAGGED: dict[str, Callable[[GatewayConfig, dict[str, str]], Any]] = {
    f"{_BASE}/apis/{{api_id}}": lambda cfg, ids: cfg.apis.get(ids["api_id"]),
    f"{_BASE}/apis/{{api_id}}/operations/{{operation_id}}": lambda cfg, ids: (
        cfg.apis[ids["api_id"]].operations.get(ids["operation_id"]) if ids["api_id"] in cfg.apis else None
    ),
    f"{_BASE}/products/{{product_id}}": lambda cfg, ids: cfg.products.get(ids["product_id"]),
    f"{_BASE}/subscriptions/{{subscription_id}}": lambda cfg, ids: cfg.subscription.find_by_id(ids["subscription_id"]),
    f"{_BASE}/backends/{{backend_id}}": lambda cfg, ids: cfg.backends.get(ids["backend_id"]),
    f"{_BASE}/named-values/{{named_value_id}}": lambda cfg, ids: cfg.named_values.get(ids["named_value_id"]),
    f"{_BASE}/policy-fragments/{{fragment_id}}": lambda cfg, ids: cfg.policy_fragments.get(ids["fragment_id"]),
    f"{_BASE}/api-version-sets/{{version_set_id}}": lambda cfg, ids: cfg.api_version_sets.get(ids["version_set_id"]),
    f"{_BASE}/schemas/{{schema_id}}": lambda cfg, ids: cfg.global_schemas.get(ids["schema_id"]),
    f"{_BASE}/tags/{{tag_id}}": lambda cfg, ids: cfg.tags.get(ids["tag_id"]),
    f"{_BASE}/groups/{{group_id}}": lambda cfg, ids: cfg.groups.get(ids["group_id"]),
    f"{_BASE}/users/{{user_id}}": lambda cfg, ids: cfg.users.get(ids["user_id"]),
}
# Saved through routes of their own, so they do not change the resource that holds them.
_SEPARATE = {"operations", "revisions", "releases", "schemas", "policies_xml", "products", "groups", "tags", "users"}
# A subscription key or secret named value is part of what is hashed, so the hash is keyed.
_ETAG_KEY = secrets.token_bytes(32)


def _etag_resource(find: Any, request: Request, response: Response) -> Any:
    """The resource whose ETag a successful, non-DELETE reply carries, or None."""
    if find is None or request.method == "DELETE" or response.status_code != 200:
        return None
    return find(request.app.state.gateway_config, request.path_params)


def _etag(resource: Any) -> str:
    if isinstance(resource, str):
        text = resource
    else:
        own = _SEPARATE - ({"products"} if hasattr(resource, "keys") else set())
        text = resource.model_dump_json(exclude=own)
    return f'"{hashlib.blake2b(text.encode(), key=_ETAG_KEY, digest_size=16).hexdigest()}"'


def check_if_match(request: Request, cfg: GatewayConfig) -> None:
    """412 when the request names a version of the resource that is not the stored one."""
    expected = request.headers.get("if-match")
    find = _TAGGED.get(getattr(request.scope.get("route"), "path", ""))
    if expected is None or expected == "*" or find is None:
        return
    resource = find(cfg, request.path_params)
    if resource is not None:
        if expected != _etag(resource):
            raise HTTPException(status_code=412, detail="Resource was modified since last retrieval.")
    elif request.method != "DELETE":
        raise HTTPException(status_code=412, detail="ETag is not allowed when creating a new entity")


class ManagementRoute(APIRoute):
    """A management route: ETags on what it returns, 204 for deleting what is not there, 400 for what cannot be saved."""

    def get_route_handler(self) -> Callable[[Request], Any]:
        handle = super().get_route_handler()
        find = _TAGGED.get(self.path)

        async def tagged(request: Request) -> Response:
            try:
                response = await handle(request)
            except ResourceNotFound:
                if request.method == "DELETE":
                    return Response(status_code=204)
                raise
            except ValidationError as exc:
                # A body that parsed, but that the configuration model refuses.
                if request.method == "GET":
                    raise
                raise refuse("; ".join(error["msg"] for error in exc.errors())) from exc
            resource = _etag_resource(find, request, response)
            if resource is not None:
                response.headers["ETag"] = _etag(resource)
            return response

        return tagged
