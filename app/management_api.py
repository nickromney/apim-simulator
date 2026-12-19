"""Management-plane REST surface (/apim/management/*) and developer portal routes.

Extracted from the ``create_app`` closure in ``app.main``. Route paths and
behaviour are pinned by ``tests/test_app_composition.py``; registration order
relative to the gateway catch-all route is preserved by including this router
at the same position the inline routes previously occupied.
"""

from __future__ import annotations

import base64
import logging
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from contextvars import ContextVar
from typing import Annotated, Any, Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.api_artifacts import ApiArtifactRequest, artifact_etag, export_artifact, plan_artifact, stage_artifact
from app.config import (
    ApiConfig,
    ApiReleaseConfig,
    ApiRevisionConfig,
    ApiSchemaConfig,
    BackendCircuitBreakerConfig,
    BackendConfig,
    BackendPoolMemberConfig,
    BackendSessionAffinityConfig,
    DiagnosticConfig,
    DiagnosticHttpMessageConfig,
    GatewayConfig,
    GlobalSchemaConfig,
    GroupConfig,
    KeyVaultNamedValueConfig,
    LoggerConfig,
    NamedValueConfig,
    OperationConfig,
    OperationParameterConfig,
    OperationRequestMetadataConfig,
    OperationResponseMetadataConfig,
    ProductConfig,
    ProductState,
    RouteAuthzConfig,
    SubscriptionScope,
    SubscriptionState,
    TagConfig,
    UserConfig,
)
from app.control_plane import api_visible_in_collection
from app.debug_credentials import replay_credential
from app.diagnostic_logging import api_diagnostic_key, validate_diagnostic
from app.email_notification_management import build_email_notification_router
from app.management_body import ManagementBody
from app.management_checks import ManagementRoute, check_if_match
from app.management_service import ManagementService, owner_from_body, private_copy_for_write
from app.named_values import mask_each, mask_secret_data
from app.operation_authoring import build_operation_authoring_router
from app.policy_inspection import inspect_effective_policy
from app.portal import (
    create_portal_subscription,
    portal_catalog,
    portal_identity_users,
    portal_subscriptions,
    portal_user_id,
    project_portal_subscription,
    render_portal_page,
)
from app.product_artifacts import (
    ProductArtifactRequest,
    export_product_artifact,
    plan_product_artifact,
    product_etag,
    stage_product_artifact,
)
from app.resource_projection import (
    project_api,
    project_api_release,
    project_api_revision,
    project_api_schema,
    project_api_tag_link,
    project_api_version_set,
    project_backend,
    project_diagnostic,
    project_global_schema,
    project_group,
    project_group_user_link,
    project_logger,
    project_named_value,
    project_operation,
    project_operation_tag_link,
    project_policy_fragment,
    project_product,
    project_product_group_link,
    project_product_tag_link,
    project_service,
    project_subscription,
    project_summary,
    project_tag,
    project_user,
    project_workspace,
    project_workspace_gateway,
)
from app.security import require_management_access
from app.workspaces import control_plane_with_owned_apis

logger = logging.getLogger("apim-simulator")


def _decode_body(content: bytes) -> dict[str, str | None]:
    if not content:
        return {"text": "", "base64": None}
    try:
        return {"text": content.decode("utf-8"), "base64": None}
    except UnicodeDecodeError:
        return {"text": None, "base64": base64.b64encode(content).decode("ascii")}


class SubscriptionUpsert(ManagementBody):
    id: str
    name: str
    state: SubscriptionState = SubscriptionState.Active
    products: list[str] = Field(default_factory=list)
    product_id: str | None = None
    scope: SubscriptionScope | None = None
    api_id: str | None = None
    all_apis: bool = False
    service_scoped: bool = False
    primary_key: str | None = None
    secondary_key: str | None = None
    workspace: str | None = None
    # The user who owns the subscription (Azure's ownerId). Without one, context.User is null.
    owner_id: str | None = None


class SubscriptionPut(ManagementBody):
    """PUT body for /subscriptions/{id}: the subscription, with its id taken from the URL."""

    read_only = frozenset({"config_key", "created_by", "keys"})

    name: str
    state: SubscriptionState = SubscriptionState.Active
    products: list[str] = Field(default_factory=list)
    product_id: str | None = None
    scope: SubscriptionScope | None = None
    api_id: str | None = None
    all_apis: bool = False
    service_scoped: bool = False
    primary_key: str | None = None
    secondary_key: str | None = None
    workspace: str | None = None
    # The user who owns the subscription (Azure's ownerId). Without one, context.User is null.
    owner_id: str | None = None


class ProductApiLinkPut(ManagementBody):
    """A link has no settings; the body may be empty or what its GET returned."""

    read_only = frozenset({"api_id", "product_id", "products"})


class SubscriptionUpdate(ManagementBody):
    name: str | None = None
    state: SubscriptionState | None = None
    products: list[str] | None = None
    product_id: str | None = None
    scope: SubscriptionScope | None = None
    api_id: str | None = None
    all_apis: bool | None = None
    service_scoped: bool | None = None


class ApiUpsert(ManagementBody):
    read_only = frozenset(
        {
            "graphql",
            "is_current",
            "is_online",
            "operations",
            "releases",
            "revision",
            "revision_description",
            "revisions",
            "schemas",
            "source_api_id",
            "tags",
            "version_description",
        }
    )

    name: str | None = None
    path: str
    upstream_base_url: str
    upstream_path_prefix: str = ""
    protocols: list[str] = Field(default_factory=lambda: ["http", "https"])
    backend: str | None = None
    # Omitted keeps the API's product links; an explicit null clears them.
    products: list[str] | None = Field(default_factory=list)
    api_version_set: str | None = None
    api_version: str | None = None
    # As Azure: an API written without it requires a subscription.
    subscription_required: bool = True
    subscription_header_names: list[str] | None = None
    subscription_query_param_names: list[str] | None = None
    subscription_key_bearer: Literal["enabled", "disabled"] | None = None
    policies_xml: str | None = None
    translate_required_query_parameters: Literal["template", "query"] = "template"
    gateways: list[str] = Field(default_factory=lambda: ["managed"])
    workspace: str | None = None


class OperationUpsert(ManagementBody):
    read_only = frozenset({"api_id"})

    name: str | None = None
    method: str = "GET"
    url_template: str
    description: str | None = None
    upstream_base_url: str | None = None
    upstream_path_prefix: str | None = None
    backend: str | None = None
    products: list[str] | None = None
    api_version_set: str | None = None
    api_version: str | None = None
    subscription_header_names: list[str] | None = None
    subscription_query_param_names: list[str] | None = None
    authz: RouteAuthzConfig | None = None
    policies_xml: str | None = None
    tags: list[str] | None = None
    template_parameters: list[OperationParameterConfig] | None = None
    request: OperationRequestMetadataConfig | None = None
    responses: list[OperationResponseMetadataConfig] | None = None


class ApiImportRequest(ManagementBody):
    name: str | None = None
    path: str | None = None
    content_format: str
    content_value: str
    upstream_base_url: str | None = None
    upstream_path_prefix: str = ""
    protocols: list[str] | None = None
    backend: str | None = None
    products: list[str] | None = None
    api_version_set: str | None = None
    api_version: str | None = None
    # Omitted keeps an existing API's setting; a new API requires a subscription.
    subscription_required: bool | None = None
    subscription_header_names: list[str] | None = None
    subscription_query_param_names: list[str] | None = None
    subscription_key_bearer: Literal["enabled", "disabled"] | None = None
    policies_xml: str | None = None
    translate_required_query_parameters: Literal["template", "query"] = "template"
    workspace: str | None = None


class ApiVersionSetUpsert(ManagementBody):
    display_name: str
    description: str | None = None
    versioning_scheme: str
    version_header_name: str | None = None
    version_query_name: str | None = None


class ApiRevisionUpsert(ManagementBody):
    description: str | None = None
    is_current: bool | None = None
    is_online: bool | None = None
    source_api_id: str | None = None
    definition: dict[str, Any] | None = None


class ApiReleaseUpsert(ManagementBody):
    name: str | None = None
    api_id: str | None = None
    notes: str | None = None
    revision: str


class ProductUpsert(ManagementBody):
    read_only = frozenset({"groups", "subscription_count", "tags"})

    name: str | None = None
    description: str | None = None
    state: ProductState = ProductState.NotPublished
    require_subscription: bool = True
    approval_required: bool = False
    subscriptions_limit: int | None = Field(default=None, ge=1)
    terms: str | None = None
    workspace: str | None = None


class PortalSubscriptionRequest(BaseModel):
    product_id: str
    name: str | None = None
    accept_terms: bool = False


class GroupUpsert(ManagementBody):
    read_only = frozenset({"products", "users"})

    name: str
    description: str | None = None
    external_id: str | None = None
    type: str = "custom"


class UserUpsert(ManagementBody):
    read_only = frozenset({"groups", "name"})

    email: str | None = None
    first_name: str | None = None
    last_name: str | None = None
    note: str | None = None
    state: str | None = None
    confirmation: str | None = None


class TagUpsert(ManagementBody):
    display_name: str | None = None


class BackendUpsert(ManagementBody):
    read_only = frozenset(
        {
            "allow_simulated_certificate",
            "ca_file",
            "client_certificate_file",
            "client_certificate_key_file",
            "crl_file",
            "verify_certificate_chain",
            "verify_certificate_name",
        }
    )

    url: str = ""
    description: str | None = None
    type: str = "single"
    pool: list[BackendPoolMemberConfig] = Field(default_factory=list)
    session_affinity: BackendSessionAffinityConfig | None = None
    circuit_breaker: BackendCircuitBreakerConfig | None = None
    auth_type: str = "none"
    basic_username: str | None = None
    basic_password: str | None = None
    managed_identity_resource: str | None = None
    authorization_scheme: str | None = None
    authorization_parameter: str | None = None
    header_credentials: dict[str, str] = Field(default_factory=dict)
    # A name may carry several values, sent as repeated parameters (as Azure's credentials.query does).
    query_credentials: dict[str, str | list[str]] = Field(default_factory=dict)
    client_certificate_thumbprints: list[str] = Field(default_factory=list)
    workspace: str | None = None


class NamedValueUpsert(ManagementBody):
    read_only = frozenset({"resolved"})

    display_name: str | None = Field(default=None, min_length=1)
    value: str | None = None
    secret: bool = False
    value_from_key_vault: KeyVaultNamedValueConfig | None = None
    workspace: str | None = None


class WorkspaceUpsert(ManagementBody):
    read_only = frozenset({"resources"})

    display_name: str | None = None
    description: str | None = None
    gateways: list[str] | None = None
    policy_fragments: list[str] | None = None


class WorkspaceGatewayUpsert(ManagementBody):
    read_only = frozenset({"workspaces"})

    display_name: str | None = None
    description: str | None = None
    host_names: list[str] = Field(default_factory=list)


class GlobalSchemaUpsert(ManagementBody, GlobalSchemaConfig):
    pass


class PolicyUpdate(ManagementBody):
    read_only = frozenset({"scope_name", "scope_type"})

    xml: str


class PolicyFragmentUpsert(ManagementBody):
    xml: str


class ReplayRequestBody(BaseModel):
    method: str = "GET"
    path: str
    query: dict[str, str] = Field(default_factory=dict)
    headers: dict[str, str] = Field(default_factory=dict)
    body_text: str | None = None
    body_base64: str | None = None


OperationUpsert.model_rebuild()


# --- Lookups -------------------------------------------------------------
#
# Each raises the 404 the management API is specified to return when the
# resource is absent, so a handler can read as the one line it really is.


def _masked(cfg: GatewayConfig, payload: Any) -> Any:
    return mask_secret_data(payload, cfg)


def _masked_each(cfg: GatewayConfig, payloads: Iterable[Any]) -> list[Any]:
    """`[_masked(cfg, payload) for payload in payloads]`, finding the secrets once instead of for each payload.

    The secrets are read after the first payload is built, as the first `_masked` call did, and not at all
    for an empty list. A listing does not change the configuration, so every payload sees the same secrets.
    """
    return mask_each(payloads, cfg)


def _config_for_management_write(request: Request) -> GatewayConfig:
    """Keep endpoint edits isolated until the service publishes them."""
    cfg: GatewayConfig = request.app.state.gateway_config
    check_if_match(request, cfg)
    return private_copy_for_write(cfg)


def _require_api_owner_write(request: Request, cfg: GatewayConfig, api_id: str, body: Any) -> None:
    """Choosing an API's workspace opens that workspace's secrets to it, so it needs a service-wide role."""
    existing = cfg.apis.get(api_id)
    if owner_from_body(body, existing) != getattr(existing, "workspace", None):
        require_management_access(request, permission="write", global_only=True)


def _summary_payload(cfg: GatewayConfig, request: Request | None = None) -> dict[str, Any]:
    trace_store = getattr(request.app.state, "trace_store", None) if request is not None else None
    return project_summary(cfg, trace_store=trace_store)


def _get_api_or_404(cfg: GatewayConfig, api_id: str) -> ApiConfig:
    api = cfg.apis.get(api_id)
    if api is None:
        raise HTTPException(status_code=404, detail="API not found")
    return api


def _get_operation_or_404(cfg: GatewayConfig, api_id: str, operation_id: str) -> OperationConfig:
    api = _get_api_or_404(cfg, api_id)
    operation = api.operations.get(operation_id)
    if operation is None:
        raise HTTPException(status_code=404, detail="Operation not found")
    return operation


def _get_api_schema_or_404(cfg: GatewayConfig, api_id: str, schema_id: str) -> ApiSchemaConfig:
    api = _get_api_or_404(cfg, api_id)
    schema = api.schemas.get(schema_id)
    if schema is None:
        raise HTTPException(status_code=404, detail="API schema not found")
    return schema


def _get_api_revision_or_404(cfg: GatewayConfig, api_id: str, revision_id: str) -> ApiRevisionConfig:
    api = _get_api_or_404(cfg, api_id)
    revision = api.revisions.get(revision_id)
    if revision is None:
        raise HTTPException(status_code=404, detail="API revision not found")
    return revision


def _get_api_release_or_404(cfg: GatewayConfig, api_id: str, release_id: str) -> ApiReleaseConfig:
    api = _get_api_or_404(cfg, api_id)
    release = api.releases.get(release_id)
    if release is None:
        raise HTTPException(status_code=404, detail="API release not found")
    return release


def _get_product_or_404(cfg: GatewayConfig, product_id: str) -> ProductConfig:
    product = cfg.products.get(product_id)
    if product is None:
        raise HTTPException(status_code=404, detail="Product not found")
    return product


def _get_group_or_404(cfg: GatewayConfig, group_id: str) -> GroupConfig:
    group = cfg.groups.get(group_id)
    if group is None:
        raise HTTPException(status_code=404, detail="Group not found")
    return group


def _get_user_or_404(cfg: GatewayConfig, user_id: str) -> UserConfig:
    user = cfg.users.get(user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    return user


def _get_tag_or_404(cfg: GatewayConfig, tag_id: str) -> TagConfig:
    tag = cfg.tags.get(tag_id)
    if tag is None:
        raise HTTPException(status_code=404, detail="Tag not found")
    return tag


def _get_backend_or_404(cfg: GatewayConfig, backend_id: str) -> BackendConfig:
    backend = cfg.backends.get(backend_id)
    if backend is None:
        raise HTTPException(status_code=404, detail="Backend not found")
    return backend


def _get_logger_or_404(cfg: GatewayConfig, logger_id: str) -> LoggerConfig:
    logger_entry = cfg.loggers.get(logger_id)
    if logger_entry is None:
        raise HTTPException(status_code=404, detail="Logger not found")
    return logger_entry


def _get_diagnostic_or_404(cfg: GatewayConfig, diagnostic_id: str) -> DiagnosticConfig:
    diagnostic = cfg.diagnostics.get(diagnostic_id)
    if diagnostic is None:
        raise HTTPException(status_code=404, detail="Diagnostic not found")
    return diagnostic


class DiagnosticUpsert(ManagementBody):
    read_only = frozenset({"api_id", "identifier", "logger_resource_id"})

    """Writable diagnostic settings; the identifier and scope come from the URL."""

    model_config = ConfigDict(extra="forbid")
    logger_id: str | None = None
    always_log_errors: bool | None = None
    backend_request: DiagnosticHttpMessageConfig | None = None
    backend_response: DiagnosticHttpMessageConfig | None = None
    frontend_request: DiagnosticHttpMessageConfig | None = None
    frontend_response: DiagnosticHttpMessageConfig | None = None
    http_correlation_protocol: str | None = None
    log_client_ip: bool | None = None
    sampling_percentage: float | None = None
    verbosity: str | None = None
    operation_name_format: str | None = None


def _write_diagnostic(
    request: Request,
    plane: Any,
    key: str,
    identifier: str,
    api_id: str | None,
    body: DiagnosticUpsert,
) -> dict[str, Any]:
    cfg = _config_for_management_write(request)
    diagnostic = DiagnosticConfig(identifier=identifier, api_id=api_id, **body.model_dump(exclude_none=True))
    validate_diagnostic(cfg, identifier, diagnostic)
    cfg.diagnostics[key] = diagnostic
    updated = plane.persist_or_apply_config(cfg)
    return _masked(updated, project_diagnostic(updated, key, updated.diagnostics[key]))


def _remove_diagnostic(request: Request, plane: Any, key: str) -> dict[str, Any]:
    cfg = _config_for_management_write(request)
    _get_diagnostic_or_404(cfg, key)
    del cfg.diagnostics[key]
    plane.persist_or_apply_config(cfg)
    return {"deleted": True, "diagnostic_id": key}


def _get_named_value_or_404(cfg: GatewayConfig, named_value_id: str) -> NamedValueConfig:
    named_value = cfg.named_values.get(named_value_id)
    if named_value is None:
        raise HTTPException(status_code=404, detail="Named value not found")
    return named_value


def _build_service_router(*, require_management_plane: Callable[[], ManagementService]) -> APIRouter:  # noqa: C901 - one branch per route registered, not per decision; see docs/complexity.md
    """Routes for the tenant's own identity, counts and summary."""
    router = APIRouter(route_class=ManagementRoute)

    @router.get("/apim/management/status")
    async def management_status(request: Request) -> dict[str, Any]:
        require_management_access(request)
        cfg: GatewayConfig = request.app.state.gateway_config
        service = project_service(cfg, trace_store=request.app.state.trace_store)
        return {
            "service": {
                "id": service["id"],
                "name": service["name"],
                "display_name": service["display_name"],
            },
            "counts": service["counts"],
            "gateway_policy_scope": service["gateway_policy_scope"],
        }

    @router.get("/apim/management/service")
    async def management_service(request: Request) -> dict[str, Any]:
        require_management_access(request)
        cfg: GatewayConfig = request.app.state.gateway_config
        return _masked(cfg, project_service(cfg, trace_store=request.app.state.trace_store))

    @router.get("/apim/management/summary")
    async def management_summary(request: Request) -> dict[str, Any]:
        require_management_access(request)
        cfg: GatewayConfig = request.app.state.gateway_config
        return _summary_payload(cfg, request)

    @router.get("/apim/management/service/artifacts")
    async def get_service_artifacts(request: Request, response: Response) -> dict[str, Any]:
        from app.service_artifacts import export_service_artifact, service_etag

        require_management_access(request, permission="read", global_only=True)
        cfg = request.app.state.gateway_config
        result = export_service_artifact(cfg)
        response.headers["ETag"] = service_etag(cfg)
        return result

    @router.post("/apim/management/service/artifacts")
    async def plan_service_artifacts(request: Request, response: Response) -> dict[str, Any]:
        from app.service_artifacts import plan_service_artifact

        require_management_access(request, permission="read", global_only=True)
        body = await _read_service_artifact_request(request)
        result = plan_service_artifact(require_management_plane(), request.app.state.gateway_config, body)
        response.headers["ETag"] = result["etag"]
        return result

    @router.put("/apim/management/service/artifacts")
    async def put_service_artifacts(request: Request, response: Response) -> dict[str, Any]:
        from app.service_artifacts import reviewed_etag, service_etag, stage_service_artifact

        require_management_access(request, permission="write", global_only=True)
        match = request.headers.get("if-match")
        if match is None:
            raise HTTPException(428, "If-Match is required")
        body = await _read_service_artifact_request(request)
        cfg = request.app.state.gateway_config
        if match != (reviewed_etag(cfg, body) if body.prune or body.reviewed else service_etag(cfg)):
            detail = (
                "The configuration or plan changed. Plan again before applying."
                if body.prune or body.reviewed
                else "The configuration changed. Plan again before applying."
            )
            raise HTTPException(412, detail)
        manager = require_management_plane()
        staged, result = stage_service_artifact(manager, cfg, body)
        updated = manager.persist_or_apply_config(staged)
        response.headers["ETag"] = service_etag(updated)
        return result

    return router


def _build_apis_router(*, require_management_plane: Callable[[], ManagementService]) -> APIRouter:  # noqa: C901 - one branch per route registered, not per decision; see docs/complexity.md
    """Routes for APIs and everything nested under one: operations, schemas, revisions, releases, tags."""
    router = APIRouter(route_class=ManagementRoute)

    @router.get("/apim/management/apis")
    async def list_apis(request: Request) -> list[dict[str, Any]]:
        grants = require_management_access(request, api_collection=True)
        cfg: GatewayConfig = request.app.state.gateway_config
        return _masked_each(
            cfg,
            (
                project_api(cfg, api_id, api)
                for api_id, api in cfg.apis.items()
                if api_visible_in_collection(grants, api_id, control_plane_with_owned_apis(cfg))
            ),
        )

    @router.get("/apim/management/apis/{api_id}")
    async def get_api(api_id: str, request: Request) -> dict[str, Any]:
        require_management_access(request)
        cfg: GatewayConfig = request.app.state.gateway_config
        api = _get_api_or_404(cfg, api_id)
        return _masked(cfg, project_api(cfg, api_id, api))

    @router.get("/apim/management/apis/{api_id}/artifacts")
    async def get_api_artifacts(api_id: str, request: Request, response: Response) -> dict[str, Any]:
        require_management_access(request, permission="read", api_id=api_id)
        cfg = request.app.state.gateway_config
        result = export_artifact(cfg, api_id)
        response.headers["ETag"] = artifact_etag(cfg, api_id)
        return result

    @router.post("/apim/management/apis/{api_id}/artifacts")
    async def plan_api_artifacts(
        api_id: str, request: Request, response: Response, body: ApiArtifactRequest
    ) -> dict[str, Any]:
        require_management_access(request, permission="read", api_id=api_id)
        plan = plan_artifact(require_management_plane(), request.app.state.gateway_config, api_id, body)
        response.headers["ETag"] = plan["etag"]
        return plan

    @router.put("/apim/management/apis/{api_id}/artifacts")
    async def put_api_artifacts(
        api_id: str, request: Request, response: Response, body: ApiArtifactRequest
    ) -> dict[str, Any]:
        require_management_access(request, permission="write", api_id=api_id)
        cfg = request.app.state.gateway_config
        match = request.headers.get("if-match")
        if match is None:
            raise HTTPException(status_code=428, detail="If-Match is required")
        if match != artifact_etag(cfg, api_id):
            raise HTTPException(status_code=412, detail="The API changed. Plan again before applying.")
        manager = require_management_plane()
        staged, result = stage_artifact(manager, cfg, api_id, body)
        updated = manager.persist_or_apply_config(staged)
        response.headers["ETag"] = artifact_etag(updated, api_id)
        return result

    @router.post("/apim/management/apis/{api_id}/import")
    async def import_api(api_id: str, request: Request, body: ApiImportRequest) -> dict[str, Any]:
        require_management_access(request)
        cfg = _config_for_management_write(request)
        _require_api_owner_write(request, cfg, api_id, body)
        updated, imported = require_management_plane().import_api(cfg, api_id, body)
        api = _get_api_or_404(updated, api_id)
        return {
            "api": _masked(updated, project_api(updated, api_id, api)),
            "import": {
                "format": imported.format,
                "operation_count": len(imported.operations),
                "upstream_base_url": imported.upstream_base_url,
                "diagnostics": imported.diagnostics,
            },
        }

    @router.put("/apim/management/apis/{api_id}")
    async def upsert_api(api_id: str, request: Request, body: ApiUpsert) -> dict[str, Any]:
        require_management_access(request)
        cfg = _config_for_management_write(request)
        _require_api_owner_write(request, cfg, api_id, body)
        updated = require_management_plane().upsert_api(cfg, api_id, body)
        api = _get_api_or_404(updated, api_id)
        return _masked(updated, project_api(updated, api_id, api))

    @router.delete("/apim/management/apis/{api_id}")
    async def delete_api(api_id: str, request: Request) -> dict[str, Any]:
        require_management_access(request)
        cfg = _config_for_management_write(request)
        updated = require_management_plane().delete_api(cfg, api_id)
        return {"deleted": True, "api_id": api_id, "remaining": len(updated.apis)}

    @router.get("/apim/management/operations")
    async def list_operations(request: Request) -> list[dict[str, Any]]:
        require_management_access(request)
        cfg: GatewayConfig = request.app.state.gateway_config
        return _masked_each(
            cfg,
            (
                project_operation(cfg, api_id, operation_id, operation)
                for api_id, api in cfg.apis.items()
                for operation_id, operation in api.operations.items()
            ),
        )

    @router.get("/apim/management/apis/{api_id}/operations")
    async def list_api_operations(api_id: str, request: Request) -> list[dict[str, Any]]:
        require_management_access(request)
        cfg: GatewayConfig = request.app.state.gateway_config
        api = _get_api_or_404(cfg, api_id)
        return _masked_each(
            cfg,
            (
                project_operation(cfg, api_id, operation_id, operation)
                for operation_id, operation in api.operations.items()
            ),
        )

    @router.get("/apim/management/apis/{api_id}/schemas")
    async def list_api_schemas(api_id: str, request: Request) -> list[dict[str, Any]]:
        require_management_access(request)
        cfg: GatewayConfig = request.app.state.gateway_config
        api = _get_api_or_404(cfg, api_id)
        return _masked_each(
            cfg, (project_api_schema(cfg, api_id, schema_id, schema) for schema_id, schema in api.schemas.items())
        )

    @router.get("/apim/management/apis/{api_id}/revisions")
    async def list_api_revisions(api_id: str, request: Request) -> list[dict[str, Any]]:
        require_management_access(request)
        cfg: GatewayConfig = request.app.state.gateway_config
        api = _get_api_or_404(cfg, api_id)
        return _masked_each(
            cfg,
            (
                project_api_revision(cfg, api_id, revision_id, revision)
                for revision_id, revision in api.revisions.items()
            ),
        )

    @router.get("/apim/management/apis/{api_id}/revisions/{revision_id}")
    async def get_api_revision(api_id: str, revision_id: str, request: Request) -> dict[str, Any]:
        require_management_access(request)
        cfg: GatewayConfig = request.app.state.gateway_config
        revision = _get_api_revision_or_404(cfg, api_id, revision_id)
        return _masked(cfg, project_api_revision(cfg, api_id, revision_id, revision))

    @router.put("/apim/management/apis/{api_id}/revisions/{revision_id}")
    async def upsert_api_revision(
        api_id: str, revision_id: str, request: Request, body: ApiRevisionUpsert
    ) -> dict[str, Any]:
        require_management_access(request)
        cfg = _config_for_management_write(request)
        updated = require_management_plane().upsert_api_revision(cfg, api_id, revision_id, body)
        stored = _get_api_revision_or_404(updated, api_id, revision_id)
        return _masked(updated, project_api_revision(updated, api_id, revision_id, stored))

    @router.delete("/apim/management/apis/{api_id}/revisions/{revision_id}")
    async def delete_api_revision(api_id: str, revision_id: str, request: Request) -> dict[str, Any]:
        require_management_access(request)
        cfg = _config_for_management_write(request)
        updated = require_management_plane().delete_api_revision(cfg, api_id, revision_id)
        return {
            "deleted": True,
            "api_id": api_id,
            "revision_id": revision_id,
            "remaining": len(updated.apis[api_id].revisions),
        }

    @router.get("/apim/management/apis/{api_id}/releases")
    async def list_api_releases(api_id: str, request: Request) -> list[dict[str, Any]]:
        require_management_access(request)
        cfg: GatewayConfig = request.app.state.gateway_config
        api = _get_api_or_404(cfg, api_id)
        return _masked_each(
            cfg, (project_api_release(cfg, api_id, release_id, release) for release_id, release in api.releases.items())
        )

    @router.get("/apim/management/apis/{api_id}/releases/{release_id}")
    async def get_api_release(api_id: str, release_id: str, request: Request) -> dict[str, Any]:
        require_management_access(request)
        cfg: GatewayConfig = request.app.state.gateway_config
        release = _get_api_release_or_404(cfg, api_id, release_id)
        return _masked(cfg, project_api_release(cfg, api_id, release_id, release))

    @router.put("/apim/management/apis/{api_id}/releases/{release_id}")
    async def upsert_api_release(
        api_id: str, release_id: str, request: Request, body: ApiReleaseUpsert
    ) -> dict[str, Any]:
        require_management_access(request)
        cfg = _config_for_management_write(request)
        updated = require_management_plane().upsert_api_release(cfg, api_id, release_id, body)
        stored = _get_api_release_or_404(updated, api_id, release_id)
        return _masked(updated, project_api_release(updated, api_id, release_id, stored))

    @router.delete("/apim/management/apis/{api_id}/releases/{release_id}")
    async def delete_api_release(api_id: str, release_id: str, request: Request) -> dict[str, Any]:
        require_management_access(request)
        cfg = _config_for_management_write(request)
        updated = require_management_plane().delete_api_release(cfg, api_id, release_id)
        return {
            "deleted": True,
            "api_id": api_id,
            "release_id": release_id,
            "remaining": len(updated.apis[api_id].releases),
        }

    @router.get("/apim/management/apis/{api_id}/tags")
    async def list_api_tags(api_id: str, request: Request) -> list[dict[str, Any]]:
        require_management_access(request)
        cfg: GatewayConfig = request.app.state.gateway_config
        api = _get_api_or_404(cfg, api_id)
        return _masked_each(
            cfg, (project_api_tag_link(cfg, api_id, tag_id, _get_tag_or_404(cfg, tag_id)) for tag_id in api.tags)
        )

    @router.get("/apim/management/apis/{api_id}/tags/{tag_id}")
    async def get_api_tag(api_id: str, tag_id: str, request: Request) -> dict[str, Any]:
        require_management_access(request)
        cfg: GatewayConfig = request.app.state.gateway_config
        api = _get_api_or_404(cfg, api_id)
        if tag_id not in api.tags:
            raise HTTPException(status_code=404, detail="API tag link not found")
        return _masked(cfg, project_api_tag_link(cfg, api_id, tag_id, _get_tag_or_404(cfg, tag_id)))

    @router.put("/apim/management/apis/{api_id}/tags/{tag_id}")
    async def put_api_tag(api_id: str, tag_id: str, request: Request) -> dict[str, Any]:
        require_management_access(request)
        cfg = _config_for_management_write(request)
        updated = require_management_plane().link_api_tag(cfg, api_id, tag_id)
        return _masked(updated, project_api_tag_link(updated, api_id, tag_id, updated.tags[tag_id]))

    @router.delete("/apim/management/apis/{api_id}/tags/{tag_id}")
    async def delete_api_tag(api_id: str, tag_id: str, request: Request) -> dict[str, Any]:
        require_management_access(request)
        cfg = _config_for_management_write(request)
        require_management_plane().unlink_api_tag(cfg, api_id, tag_id)
        return {"deleted": True, "api_id": api_id, "tag_id": tag_id}

    @router.get("/apim/management/apis/{api_id}/schemas/{schema_id}")
    async def get_api_schema(api_id: str, schema_id: str, request: Request) -> dict[str, Any]:
        require_management_access(request)
        cfg: GatewayConfig = request.app.state.gateway_config
        schema = _get_api_schema_or_404(cfg, api_id, schema_id)
        return _masked(cfg, project_api_schema(cfg, api_id, schema_id, schema))

    @router.get("/apim/management/apis/{api_id}/operations/{operation_id}")
    async def get_api_operation(api_id: str, operation_id: str, request: Request) -> dict[str, Any]:
        require_management_access(request)
        cfg: GatewayConfig = request.app.state.gateway_config
        operation = _get_operation_or_404(cfg, api_id, operation_id)
        return _masked(cfg, project_operation(cfg, api_id, operation_id, operation))

    @router.get("/apim/management/apis/{api_id}/operations/{operation_id}/tags")
    async def list_api_operation_tags(api_id: str, operation_id: str, request: Request) -> list[dict[str, Any]]:
        require_management_access(request)
        cfg: GatewayConfig = request.app.state.gateway_config
        operation = _get_operation_or_404(cfg, api_id, operation_id)
        return _masked_each(
            cfg,
            (
                project_operation_tag_link(cfg, api_id, operation_id, tag_id, _get_tag_or_404(cfg, tag_id))
                for tag_id in operation.tags
            ),
        )

    @router.get("/apim/management/apis/{api_id}/operations/{operation_id}/tags/{tag_id}")
    async def get_api_operation_tag(api_id: str, operation_id: str, tag_id: str, request: Request) -> dict[str, Any]:
        require_management_access(request)
        cfg: GatewayConfig = request.app.state.gateway_config
        operation = _get_operation_or_404(cfg, api_id, operation_id)
        if tag_id not in operation.tags:
            raise HTTPException(status_code=404, detail="Operation tag link not found")
        return _masked(
            cfg,
            project_operation_tag_link(cfg, api_id, operation_id, tag_id, _get_tag_or_404(cfg, tag_id)),
        )

    @router.put("/apim/management/apis/{api_id}/operations/{operation_id}/tags/{tag_id}")
    async def put_api_operation_tag(api_id: str, operation_id: str, tag_id: str, request: Request) -> dict[str, Any]:
        require_management_access(request)
        cfg = _config_for_management_write(request)
        updated = require_management_plane().link_operation_tag(cfg, api_id, operation_id, tag_id)
        return _masked(
            updated,
            project_operation_tag_link(updated, api_id, operation_id, tag_id, updated.tags[tag_id]),
        )

    @router.delete("/apim/management/apis/{api_id}/operations/{operation_id}/tags/{tag_id}")
    async def delete_api_operation_tag(api_id: str, operation_id: str, tag_id: str, request: Request) -> dict[str, Any]:
        require_management_access(request)
        cfg = _config_for_management_write(request)
        require_management_plane().unlink_operation_tag(cfg, api_id, operation_id, tag_id)
        return {"deleted": True, "api_id": api_id, "operation_id": operation_id, "tag_id": tag_id}

    @router.put("/apim/management/apis/{api_id}/operations/{operation_id}")
    async def upsert_api_operation(
        api_id: str, operation_id: str, request: Request, body: OperationUpsert
    ) -> dict[str, Any]:
        require_management_access(request)
        cfg = _config_for_management_write(request)
        updated = require_management_plane().upsert_api_operation(cfg, api_id, operation_id, body)
        operation = _get_operation_or_404(updated, api_id, operation_id)
        return _masked(updated, project_operation(updated, api_id, operation_id, operation))

    @router.delete("/apim/management/apis/{api_id}/operations/{operation_id}")
    async def delete_api_operation(api_id: str, operation_id: str, request: Request) -> dict[str, Any]:
        require_management_access(request)
        cfg = _config_for_management_write(request)
        updated = require_management_plane().delete_api_operation(cfg, api_id, operation_id)
        return {
            "deleted": True,
            "api_id": api_id,
            "operation_id": operation_id,
            "remaining": len(updated.apis[api_id].operations),
        }

    return router


def _build_policy_router(*, require_management_plane: Callable[[], ManagementService]) -> APIRouter:  # noqa: C901 - one branch per route registered, not per decision; see docs/complexity.md
    """Routes for policy documents at each scope, plus the trace store and request replay."""
    router = APIRouter(route_class=ManagementRoute)

    def _policy_scope_target(cfg: GatewayConfig, scope_type: str, scope_name: str) -> Any:
        return require_management_plane().policy_scope_target(cfg, scope_type, scope_name)

    def _policy_xml_for_target(target: Any) -> str:
        return require_management_plane().policy_xml_for_target(target)

    @router.get("/apim/management/policies/{scope_type}/{scope_name:path}")
    async def management_get_policy(
        scope_type: str,
        scope_name: str,
        request: Request,
        response: Response,
        effective: bool = False,
        product_id: str | None = None,
    ) -> dict[str, Any]:
        require_management_access(request)
        cfg: GatewayConfig = request.app.state.gateway_config
        target = _policy_scope_target(cfg, scope_type, scope_name)
        if effective:
            return _masked(
                cfg,
                {
                    "scope_type": scope_type,
                    "scope_name": scope_name,
                    "effective": True,
                    "product_id": product_id,
                    "xml": inspect_effective_policy(
                        cfg, scope_type=scope_type, scope_name=scope_name, target=target, product_id=product_id
                    ),
                },
            )
        if scope_type.lower() == "api":
            response.headers["ETag"] = require_management_plane().policy_etag(scope_name, target)
        return _masked(
            cfg,
            {
                "scope_type": scope_type,
                "scope_name": scope_name,
                "xml": _policy_xml_for_target(target),
            },
        )

    @router.post("/apim/management/policies/api/{scope_name:path}")
    async def management_plan_api_policy(
        scope_name: str, request: Request, response: Response, body: PolicyUpdate
    ) -> dict[str, str]:
        require_management_access(request, permission="read", api_id=scope_name)
        plan = require_management_plane().plan_api_policy(request.app.state.gateway_config, scope_name, body.xml)
        response.headers["ETag"] = plan["etag"]
        return plan

    @router.put("/apim/management/policies/{scope_type}/{scope_name:path}")
    async def management_put_policy(
        scope_type: str,
        scope_name: str,
        request: Request,
        response: Response,
        body: PolicyUpdate,
    ) -> dict[str, Any]:
        require_management_access(request)
        cfg = _config_for_management_write(request)
        manager = require_management_plane()
        updated = manager.put_policy(cfg, scope_type, scope_name, body.xml, if_match=request.headers.get("if-match"))
        target = manager.policy_scope_target(updated, scope_type, scope_name)
        if scope_type.lower() == "api":
            response.headers["ETag"] = manager.policy_etag(scope_name, target)
        return {
            "scope_type": scope_type,
            "scope_name": scope_name,
            "xml": manager.policy_xml_for_target(target),
        }

    @router.delete("/apim/management/policies/{scope_type}/{scope_name:path}")
    async def management_delete_policy(scope_type: str, scope_name: str, request: Request) -> dict[str, Any]:
        require_management_access(request)
        cfg = _config_for_management_write(request)
        require_management_plane().delete_policy(cfg, scope_type, scope_name, if_match=request.headers.get("if-match"))
        return {"deleted": True, "scope_type": scope_type, "scope_name": scope_name}

    @router.get("/apim/management/traces")
    async def management_traces(request: Request, limit: int = 50) -> dict[str, Any]:
        require_management_access(request)
        trace_store: dict[str, Any] = request.app.state.trace_store
        items = sorted(trace_store.values(), key=lambda item: item.get("created_at", ""), reverse=True)
        return {"items": items[: max(1, min(limit, 200))]}

    @router.post("/apim/management/replay")
    async def management_replay(request: Request, body: ReplayRequestBody) -> dict[str, Any]:
        require_management_access(request)
        path = body.path if body.path.startswith("/") else f"/{body.path}"
        if path.startswith("/apim/management") or path.startswith("/apim/admin"):
            raise HTTPException(status_code=400, detail="Replay path must target gateway routes")

        headers = dict(body.headers)
        content = b""
        if body.body_base64 is not None:
            try:
                content = base64.b64decode(body.body_base64, validate=True)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail="Invalid base64 replay body") from exc
        elif body.body_text is not None:
            content = body.body_text.encode("utf-8")

        transport = httpx.ASGITransport(app=request.app)
        with replay_credential(request.app) as debug_token:
            if not any(name.lower() == "apim-debug-authorization" for name in headers):
                headers["Apim-Debug-Authorization"] = debug_token
            async with httpx.AsyncClient(transport=transport, base_url="https://apim-replay.local") as replay_client:
                started = time.perf_counter()
                response = await replay_client.request(
                    body.method.upper(),
                    path,
                    # HTTPX drops a query already in the path when params is given, even when empty.
                    params=httpx.QueryParams(path.partition("?")[2]).merge(body.query) if body.query else None,
                    headers=headers,
                    content=content,
                )
                elapsed_ms = round((time.perf_counter() - started) * 1000, 3)

        trace_id = response.headers.get("x-apim-trace-id")
        decoded = _decode_body(response.content)
        return {
            "request": body.model_dump(),
            "response": {
                "status_code": response.status_code,
                "headers": dict(response.headers),
                "body_text": decoded["text"],
                "body_base64": decoded["base64"],
            },
            "elapsed_ms": elapsed_ms,
            "trace_id": trace_id,
            "trace": request.app.state.trace_store.get(trace_id) if trace_id else None,
        }

    return router


async def _read_service_artifact_request(request: Request):
    from app.service_artifacts import ServiceArtifactRequest

    try:
        return ServiceArtifactRequest.model_validate(await request.json())
    except (ValueError, ValidationError) as exc:
        raise HTTPException(400, "Invalid service artifact request; check artifact and override field types") from exc


async def _read_product_artifact_request(request: Request) -> ProductArtifactRequest:
    try:
        payload = await request.json()
        return ProductArtifactRequest.model_validate(payload)
    except (ValueError, ValidationError) as exc:
        raise HTTPException(400, "Invalid product artifact request; check artifact and override field types") from exc


def _build_products_router(*, require_management_plane: Callable[[], ManagementService]) -> APIRouter:  # noqa: C901 - one branch per route registered, not per decision; see docs/complexity.md
    """Routes for products, their group and tag grants, and the tag catalogue."""
    router = APIRouter(route_class=ManagementRoute)

    @router.get("/apim/management/products")
    async def list_products(request: Request) -> list[dict[str, Any]]:
        require_management_access(request)
        cfg: GatewayConfig = request.app.state.gateway_config
        return _masked_each(
            cfg, (project_product(cfg, product_id, product) for product_id, product in cfg.products.items())
        )

    @router.get("/apim/management/products/{product_id}")
    async def get_product(product_id: str, request: Request) -> dict[str, Any]:
        require_management_access(request)
        cfg: GatewayConfig = request.app.state.gateway_config
        product = _get_product_or_404(cfg, product_id)
        return _masked(cfg, project_product(cfg, product_id, product))

    @router.get("/apim/management/products/{product_id}/artifacts")
    async def get_product_artifacts(product_id: str, request: Request, response: Response) -> dict[str, Any]:
        require_management_access(request, permission="read", global_only=True)
        cfg = request.app.state.gateway_config
        result = export_product_artifact(cfg, product_id)
        response.headers["ETag"] = product_etag(cfg, product_id)
        return result

    @router.post("/apim/management/products/{product_id}/artifacts")
    async def plan_product_artifacts(product_id: str, request: Request, response: Response) -> dict[str, Any]:
        require_management_access(request, permission="read", global_only=True)
        body = await _read_product_artifact_request(request)
        result = plan_product_artifact(require_management_plane(), request.app.state.gateway_config, product_id, body)
        response.headers["ETag"] = result["etag"]
        return result

    @router.put("/apim/management/products/{product_id}/artifacts")
    async def put_product_artifacts(product_id: str, request: Request, response: Response) -> dict[str, Any]:
        require_management_access(request, permission="write", global_only=True)
        match = request.headers.get("if-match")
        if match is None:
            raise HTTPException(428, "If-Match is required")
        body = await _read_product_artifact_request(request)
        cfg = request.app.state.gateway_config
        if match != product_etag(cfg, product_id):
            raise HTTPException(412, "The configuration changed. Plan again before applying.")
        manager = require_management_plane()
        staged, result = stage_product_artifact(manager, cfg, product_id, body)
        updated = manager.persist_or_apply_config(staged)
        response.headers["ETag"] = product_etag(updated, product_id)
        return result

    @router.put("/apim/management/products/{product_id}")
    async def upsert_product(product_id: str, request: Request, body: ProductUpsert) -> dict[str, Any]:
        require_management_access(request)
        cfg = _config_for_management_write(request)
        updated = require_management_plane().upsert_product(cfg, product_id, body)
        product = _get_product_or_404(updated, product_id)
        return _masked(updated, project_product(updated, product_id, product))

    @router.delete("/apim/management/products/{product_id}")
    async def delete_product(
        product_id: str,
        request: Request,
        delete_subscriptions: Annotated[bool, Query(alias="deleteSubscriptions")] = False,
    ) -> dict[str, Any]:
        require_management_access(request)
        cfg = _config_for_management_write(request)
        updated = require_management_plane().delete_product(cfg, product_id, delete_subscriptions=delete_subscriptions)
        return {"deleted": True, "product_id": product_id, "remaining": len(updated.products)}

    @router.get("/apim/management/products/{product_id}/apis/{api_id}")
    async def get_product_api_link(product_id: str, api_id: str, request: Request) -> dict[str, Any]:
        require_management_access(request)
        cfg: GatewayConfig = request.app.state.gateway_config
        require_management_plane().get_product_api_link(cfg, product_id, api_id)
        return {"product_id": product_id, "api_id": api_id, "products": cfg.apis[api_id].products}

    @router.put("/apim/management/products/{product_id}/apis/{api_id}")
    async def link_product_api(
        product_id: str, api_id: str, request: Request, body: ProductApiLinkPut | None = None
    ) -> dict[str, Any]:
        require_management_access(request)
        cfg = _config_for_management_write(request)
        updated = require_management_plane().link_product_api(cfg, product_id, api_id)
        return {"product_id": product_id, "api_id": api_id, "products": updated.apis[api_id].products}

    @router.delete("/apim/management/products/{product_id}/apis/{api_id}")
    async def unlink_product_api(product_id: str, api_id: str, request: Request) -> dict[str, Any]:
        require_management_access(request)
        cfg = _config_for_management_write(request)
        updated = require_management_plane().unlink_product_api(cfg, product_id, api_id)
        return {"product_id": product_id, "api_id": api_id, "products": updated.apis[api_id].products}

    @router.get("/apim/management/products/{product_id}/groups")
    async def list_product_groups(product_id: str, request: Request) -> list[dict[str, Any]]:
        require_management_access(request)
        cfg: GatewayConfig = request.app.state.gateway_config
        product = _get_product_or_404(cfg, product_id)
        return _masked_each(
            cfg,
            (
                project_product_group_link(cfg, product_id, group_id, _get_group_or_404(cfg, group_id))
                for group_id in product.groups
            ),
        )

    @router.get("/apim/management/products/{product_id}/groups/{group_id}")
    async def get_product_group(product_id: str, group_id: str, request: Request) -> dict[str, Any]:
        require_management_access(request)
        cfg: GatewayConfig = request.app.state.gateway_config
        product = _get_product_or_404(cfg, product_id)
        if group_id not in product.groups:
            raise HTTPException(status_code=404, detail="Product group link not found")
        return _masked(cfg, project_product_group_link(cfg, product_id, group_id, _get_group_or_404(cfg, group_id)))

    @router.put("/apim/management/products/{product_id}/groups/{group_id}")
    async def put_product_group(product_id: str, group_id: str, request: Request) -> dict[str, Any]:
        require_management_access(request)
        cfg = _config_for_management_write(request)
        updated = require_management_plane().link_product_group(cfg, product_id, group_id)
        return _masked(updated, project_product_group_link(updated, product_id, group_id, updated.groups[group_id]))

    @router.delete("/apim/management/products/{product_id}/groups/{group_id}")
    async def delete_product_group(product_id: str, group_id: str, request: Request) -> dict[str, Any]:
        require_management_access(request)
        cfg = _config_for_management_write(request)
        require_management_plane().unlink_product_group(cfg, product_id, group_id)
        return {"deleted": True, "product_id": product_id, "group_id": group_id}

    @router.get("/apim/management/products/{product_id}/tags")
    async def list_product_tags(product_id: str, request: Request) -> list[dict[str, Any]]:
        require_management_access(request)
        cfg: GatewayConfig = request.app.state.gateway_config
        product = _get_product_or_404(cfg, product_id)
        return _masked_each(
            cfg,
            (
                project_product_tag_link(cfg, product_id, tag_id, _get_tag_or_404(cfg, tag_id))
                for tag_id in product.tags
            ),
        )

    @router.get("/apim/management/products/{product_id}/tags/{tag_id}")
    async def get_product_tag(product_id: str, tag_id: str, request: Request) -> dict[str, Any]:
        require_management_access(request)
        cfg: GatewayConfig = request.app.state.gateway_config
        product = _get_product_or_404(cfg, product_id)
        if tag_id not in product.tags:
            raise HTTPException(status_code=404, detail="Product tag link not found")
        return _masked(cfg, project_product_tag_link(cfg, product_id, tag_id, _get_tag_or_404(cfg, tag_id)))

    @router.put("/apim/management/products/{product_id}/tags/{tag_id}")
    async def put_product_tag(product_id: str, tag_id: str, request: Request) -> dict[str, Any]:
        require_management_access(request)
        cfg = _config_for_management_write(request)
        updated = require_management_plane().link_product_tag(cfg, product_id, tag_id)
        return _masked(updated, project_product_tag_link(updated, product_id, tag_id, updated.tags[tag_id]))

    @router.delete("/apim/management/products/{product_id}/tags/{tag_id}")
    async def delete_product_tag(product_id: str, tag_id: str, request: Request) -> dict[str, Any]:
        require_management_access(request)
        cfg = _config_for_management_write(request)
        require_management_plane().unlink_product_tag(cfg, product_id, tag_id)
        return {"deleted": True, "product_id": product_id, "tag_id": tag_id}

    @router.get("/apim/management/tags")
    async def list_tags(request: Request) -> list[dict[str, Any]]:
        require_management_access(request)
        cfg: GatewayConfig = request.app.state.gateway_config
        return _masked_each(cfg, (project_tag(cfg, tag_id, tag) for tag_id, tag in cfg.tags.items()))

    @router.get("/apim/management/tags/{tag_id}")
    async def get_tag(tag_id: str, request: Request) -> dict[str, Any]:
        require_management_access(request)
        cfg: GatewayConfig = request.app.state.gateway_config
        tag = _get_tag_or_404(cfg, tag_id)
        return _masked(cfg, project_tag(cfg, tag_id, tag))

    @router.put("/apim/management/tags/{tag_id}")
    async def upsert_tag(tag_id: str, request: Request, body: TagUpsert) -> dict[str, Any]:
        require_management_access(request)
        cfg = _config_for_management_write(request)
        updated = require_management_plane().upsert_tag(cfg, tag_id, body)
        tag = _get_tag_or_404(updated, tag_id)
        return _masked(updated, project_tag(updated, tag_id, tag))

    @router.delete("/apim/management/tags/{tag_id}")
    async def delete_tag(tag_id: str, request: Request) -> dict[str, Any]:
        require_management_access(request)
        cfg = _config_for_management_write(request)
        updated = require_management_plane().delete_tag(cfg, tag_id)
        return {"deleted": True, "tag_id": tag_id, "remaining": len(updated.tags)}

    return router


def _build_subscriptions_router(*, require_management_plane: Callable[[], ManagementService]) -> APIRouter:  # noqa: C901 - one branch per route registered, not per decision; see docs/complexity.md
    """Routes for subscription keys and their lifecycle."""
    router = APIRouter(route_class=ManagementRoute)

    @router.get("/apim/management/subscriptions")
    async def list_subscriptions(request: Request) -> list[dict[str, Any]]:
        require_management_access(request)
        cfg: GatewayConfig = request.app.state.gateway_config
        return _masked_each(
            cfg,
            (
                project_subscription(cfg, config_key, subscription)
                for config_key, subscription in cfg.subscription.subscriptions.items()
            ),
        )

    @router.get("/apim/management/subscriptions/{subscription_id}")
    async def get_subscription(subscription_id: str, request: Request) -> dict[str, Any]:
        require_management_access(request)
        cfg: GatewayConfig = request.app.state.gateway_config
        entry = cfg.subscription.find_entry(subscription_id)
        if entry is None:
            raise HTTPException(status_code=404, detail="Subscription not found")
        config_key, subscription = entry
        return _masked(cfg, project_subscription(cfg, config_key, subscription))

    @router.post("/apim/management/subscriptions")
    async def create_subscription(request: Request, body: SubscriptionUpsert) -> dict[str, Any]:
        require_management_access(request)
        cfg = _config_for_management_write(request)
        manager = require_management_plane()
        updated = manager.create_subscription(cfg, body)
        entry = manager.find_subscription_entry(updated, body.id)
        if entry is None:
            raise HTTPException(status_code=500, detail="Subscription persistence failed")
        config_key, subscription = entry
        return _masked(updated, project_subscription(updated, config_key, subscription))

    @router.put("/apim/management/subscriptions/{subscription_id}")
    async def put_subscription(subscription_id: str, request: Request, body: SubscriptionPut) -> dict[str, Any]:
        require_management_access(request)
        cfg = _config_for_management_write(request)
        manager = require_management_plane()
        upsert = SubscriptionUpsert(id=subscription_id, **body.model_dump(exclude_unset=True))
        updated = manager.put_subscription(cfg, upsert)
        entry = manager.find_subscription_entry(updated, subscription_id)
        if entry is None:
            raise HTTPException(status_code=500, detail="Subscription persistence failed")
        config_key, subscription = entry
        return _masked(updated, project_subscription(updated, config_key, subscription))

    @router.patch("/apim/management/subscriptions/{subscription_id}")
    async def update_subscription(request: Request, subscription_id: str, body: SubscriptionUpdate) -> dict[str, Any]:
        require_management_access(request)
        cfg = _config_for_management_write(request)
        manager = require_management_plane()
        updated = manager.update_subscription(cfg, subscription_id, body)
        entry = manager.find_subscription_entry(updated, subscription_id)
        if entry is None:
            raise HTTPException(status_code=500, detail="Subscription persistence failed")
        config_key, subscription = entry
        return _masked(updated, project_subscription(updated, config_key, subscription))

    @router.delete("/apim/management/subscriptions/{subscription_id}")
    async def delete_subscription(subscription_id: str, request: Request) -> dict[str, Any]:
        require_management_access(request)
        cfg = _config_for_management_write(request)
        updated = require_management_plane().delete_subscription(cfg, subscription_id)
        return {
            "deleted": True,
            "subscription_id": subscription_id,
            "remaining": len(updated.subscription.subscriptions),
        }

    @router.post("/apim/management/subscriptions/{subscription_id}/rotate")
    async def management_rotate_subscription_key(
        subscription_id: str, request: Request, key: str = "secondary"
    ) -> dict[str, Any]:
        require_management_access(request)
        cfg = _config_for_management_write(request)
        manager = require_management_plane()
        updated, new_key = manager.rotate_subscription_key(cfg, subscription_id, key)
        entry = manager.find_subscription_entry(updated, subscription_id)
        if entry is None:
            raise HTTPException(status_code=500, detail="Subscription persistence failed")
        config_key, subscription = entry
        return {
            "subscription_id": subscription.id,
            "subscription_name": subscription.name,
            "rotated": key,
            "new_key": new_key,
            "subscription": _masked(updated, project_subscription(updated, config_key, subscription)),
        }

    return router


def _build_portal_router(*, require_management_plane: Callable[[], ManagementService]) -> APIRouter:  # noqa: C901 - one branch per route registered, not per decision; see docs/complexity.md
    """Routes for the developer portal's self-service surface."""
    router = APIRouter(route_class=ManagementRoute)

    def _require_portal_enabled(cfg: GatewayConfig) -> None:
        if not cfg.portal.enabled:
            raise HTTPException(status_code=404, detail="Portal is not enabled")

    def _portal_user_id(request: Request, cfg: GatewayConfig) -> str:
        return portal_user_id(request, cfg)

    @router.get("/apim/portal", response_class=HTMLResponse)
    async def portal_page(request: Request) -> HTMLResponse:
        cfg: GatewayConfig = request.app.state.gateway_config
        _require_portal_enabled(cfg)
        return HTMLResponse(
            render_portal_page(
                cfg.portal_content.published,
                user_header=cfg.portal.user_header,
                gateway_url=str(request.base_url).rstrip("/"),
            ),
            headers={"Cache-Control": "no-cache"},
        )

    @router.get("/apim/portal/users")
    async def portal_list_users(request: Request, response: Response) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        cfg: GatewayConfig = request.app.state.gateway_config
        _require_portal_enabled(cfg)
        return portal_identity_users(request, cfg)

    @router.get("/apim/portal/catalog")
    async def portal_get_catalog(request: Request, response: Response) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        cfg: GatewayConfig = request.app.state.gateway_config
        _require_portal_enabled(cfg)
        return portal_catalog(cfg, _portal_user_id(request, cfg))

    @router.get("/apim/portal/subscriptions")
    async def portal_list_subscriptions(request: Request, response: Response) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        cfg: GatewayConfig = request.app.state.gateway_config
        _require_portal_enabled(cfg)
        return portal_subscriptions(cfg, _portal_user_id(request, cfg))

    @router.get("/apim/portal/apis/{api_id}/openapi")
    async def portal_api_openapi(api_id: str, request: Request, response: Response) -> dict[str, Any]:
        from app.scalar_portal import portal_openapi

        response.headers["Cache-Control"] = "no-store"
        cfg: GatewayConfig = request.app.state.gateway_config
        _require_portal_enabled(cfg)
        return portal_openapi(cfg, _portal_user_id(request, cfg), api_id)

    @router.get("/apim/portal/reference", response_class=HTMLResponse)
    async def portal_reference(request: Request) -> HTMLResponse:
        from app.scalar_portal import scalar_reference_page

        _require_portal_enabled(request.app.state.gateway_config)
        return scalar_reference_page()

    @router.get("/apim/portal/assets/{asset}")
    async def portal_asset(asset: str, request: Request) -> Response:
        from app.scalar_portal import scalar_asset

        _require_portal_enabled(request.app.state.gateway_config)
        return scalar_asset(request, asset)

    @router.post("/apim/portal/subscriptions", status_code=201)
    async def portal_request_subscription(
        request: Request, body: PortalSubscriptionRequest, response: Response
    ) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        cfg = _config_for_management_write(request)
        _require_portal_enabled(cfg)
        user_id = _portal_user_id(request, cfg)
        subscription = create_portal_subscription(cfg, user_id, body.product_id, body.name, body.accept_terms)
        updated = require_management_plane().persist_or_apply_config(cfg)
        persisted = updated.subscription.subscriptions.get(subscription.id)
        if persisted is None:
            raise HTTPException(status_code=500, detail="Subscription persistence failed")
        notification_runtime = getattr(request.app.state, "notification_runtime", None)
        if notification_runtime is not None:
            notification_runtime.subscription_created(updated, persisted)
        return project_portal_subscription(persisted)

    return router


def _build_infrastructure_router(*, require_management_plane: Callable[[], ManagementService]) -> APIRouter:  # noqa: C901 - one branch per route registered, not per decision; see docs/complexity.md
    """Routes for backends, named values, loggers and diagnostics."""
    router = APIRouter(route_class=ManagementRoute)

    @router.get("/apim/management/backends")
    async def list_backends(request: Request) -> list[dict[str, Any]]:
        require_management_access(request)
        cfg: GatewayConfig = request.app.state.gateway_config
        return _masked_each(
            cfg, (project_backend(cfg, backend_id, backend) for backend_id, backend in cfg.backends.items())
        )

    @router.get("/apim/management/backends/{backend_id}")
    async def get_backend(backend_id: str, request: Request) -> dict[str, Any]:
        require_management_access(request)
        cfg: GatewayConfig = request.app.state.gateway_config
        backend = _get_backend_or_404(cfg, backend_id)
        return _masked(cfg, project_backend(cfg, backend_id, backend))

    @router.put("/apim/management/backends/{backend_id}")
    async def upsert_backend(backend_id: str, request: Request, body: BackendUpsert) -> dict[str, Any]:
        require_management_access(request)
        cfg = _config_for_management_write(request)
        updated = require_management_plane().upsert_backend(cfg, backend_id, body)
        backend = _get_backend_or_404(updated, backend_id)
        return _masked(updated, project_backend(updated, backend_id, backend))

    @router.delete("/apim/management/backends/{backend_id}")
    async def delete_backend(backend_id: str, request: Request) -> dict[str, Any]:
        require_management_access(request)
        cfg = _config_for_management_write(request)
        updated = require_management_plane().delete_backend(cfg, backend_id)
        return {"deleted": True, "backend_id": backend_id, "remaining": len(updated.backends)}

    @router.get("/apim/management/named-values")
    async def list_named_values(request: Request) -> list[dict[str, Any]]:
        require_management_access(request)
        cfg: GatewayConfig = request.app.state.gateway_config
        return _masked_each(
            cfg,
            (
                project_named_value(cfg, named_value_id, named_value)
                for named_value_id, named_value in cfg.named_values.items()
            ),
        )

    @router.get("/apim/management/named-values/{named_value_id}")
    async def get_named_value(named_value_id: str, request: Request) -> dict[str, Any]:
        require_management_access(request)
        cfg: GatewayConfig = request.app.state.gateway_config
        named_value = _get_named_value_or_404(cfg, named_value_id)
        return _masked(cfg, project_named_value(cfg, named_value_id, named_value))

    @router.get("/apim/management/loggers")
    async def list_loggers(request: Request) -> list[dict[str, Any]]:
        require_management_access(request)
        cfg: GatewayConfig = request.app.state.gateway_config
        return _masked_each(cfg, (project_logger(cfg, logger_id, logger) for logger_id, logger in cfg.loggers.items()))

    @router.get("/apim/management/loggers/{logger_id}")
    async def get_logger(logger_id: str, request: Request) -> dict[str, Any]:
        require_management_access(request)
        cfg: GatewayConfig = request.app.state.gateway_config
        logger_entry = _get_logger_or_404(cfg, logger_id)
        return _masked(cfg, project_logger(cfg, logger_id, logger_entry))

    @router.get("/apim/management/diagnostics")
    async def list_diagnostics(request: Request) -> list[dict[str, Any]]:
        require_management_access(request)
        cfg: GatewayConfig = request.app.state.gateway_config
        return _masked_each(
            cfg,
            (
                project_diagnostic(cfg, diagnostic_id, diagnostic)
                for diagnostic_id, diagnostic in cfg.diagnostics.items()
            ),
        )

    @router.get("/apim/management/diagnostics/{diagnostic_id}")
    async def get_diagnostic(diagnostic_id: str, request: Request) -> dict[str, Any]:
        require_management_access(request)
        cfg: GatewayConfig = request.app.state.gateway_config
        diagnostic = _get_diagnostic_or_404(cfg, diagnostic_id)
        return _masked(cfg, project_diagnostic(cfg, diagnostic_id, diagnostic))

    @router.put("/apim/management/diagnostics/{diagnostic_id}")
    async def upsert_diagnostic(diagnostic_id: str, request: Request, body: DiagnosticUpsert) -> dict[str, Any]:
        require_management_access(request)
        return _write_diagnostic(request, require_management_plane(), diagnostic_id, diagnostic_id, None, body)

    @router.delete("/apim/management/diagnostics/{diagnostic_id}")
    async def delete_diagnostic(diagnostic_id: str, request: Request) -> dict[str, Any]:
        require_management_access(request)
        return _remove_diagnostic(request, require_management_plane(), diagnostic_id)

    @router.get("/apim/management/apis/{api_id}/diagnostics")
    async def list_api_diagnostics(api_id: str, request: Request) -> list[dict[str, Any]]:
        require_management_access(request)
        cfg: GatewayConfig = request.app.state.gateway_config
        _get_api_or_404(cfg, api_id)
        return _masked_each(
            cfg,
            (
                project_diagnostic(cfg, key, diagnostic)
                for key, diagnostic in cfg.diagnostics.items()
                if diagnostic.api_id == api_id
            ),
        )

    @router.get("/apim/management/apis/{api_id}/diagnostics/{diagnostic_id}")
    async def get_api_diagnostic(api_id: str, diagnostic_id: str, request: Request) -> dict[str, Any]:
        require_management_access(request)
        cfg: GatewayConfig = request.app.state.gateway_config
        _get_api_or_404(cfg, api_id)
        key = api_diagnostic_key(api_id, diagnostic_id)
        return _masked(cfg, project_diagnostic(cfg, key, _get_diagnostic_or_404(cfg, key)))

    @router.put("/apim/management/apis/{api_id}/diagnostics/{diagnostic_id}")
    async def upsert_api_diagnostic(
        api_id: str, diagnostic_id: str, request: Request, body: DiagnosticUpsert
    ) -> dict[str, Any]:
        require_management_access(request)
        _get_api_or_404(request.app.state.gateway_config, api_id)
        key = api_diagnostic_key(api_id, diagnostic_id)
        return _write_diagnostic(request, require_management_plane(), key, diagnostic_id, api_id, body)

    @router.delete("/apim/management/apis/{api_id}/diagnostics/{diagnostic_id}")
    async def delete_api_diagnostic(api_id: str, diagnostic_id: str, request: Request) -> dict[str, Any]:
        require_management_access(request)
        _get_api_or_404(request.app.state.gateway_config, api_id)
        return _remove_diagnostic(request, require_management_plane(), api_diagnostic_key(api_id, diagnostic_id))

    @router.put("/apim/management/named-values/{named_value_id}")
    async def upsert_named_value(named_value_id: str, request: Request, body: NamedValueUpsert) -> dict[str, Any]:
        require_management_access(request)
        cfg = _config_for_management_write(request)
        updated = require_management_plane().upsert_named_value(cfg, named_value_id, body)
        named_value = _get_named_value_or_404(updated, named_value_id)
        return _masked(updated, project_named_value(updated, named_value_id, named_value))

    @router.get("/apim/management/schemas")
    async def list_global_schemas(request: Request) -> list[dict[str, Any]]:
        require_management_access(request)
        cfg: GatewayConfig = request.app.state.gateway_config
        return _masked_each(
            cfg, (project_global_schema(cfg, schema_id, schema) for schema_id, schema in cfg.global_schemas.items())
        )

    @router.get("/apim/management/schemas/{schema_id}")
    async def get_global_schema(schema_id: str, request: Request) -> dict[str, Any]:
        require_management_access(request)
        cfg: GatewayConfig = request.app.state.gateway_config
        schema = cfg.global_schemas.get(schema_id)
        if schema is None:
            raise HTTPException(status_code=404, detail="Global schema not found")
        return _masked(cfg, project_global_schema(cfg, schema_id, schema))

    @router.put("/apim/management/schemas/{schema_id}")
    async def upsert_global_schema(schema_id: str, request: Request, body: GlobalSchemaUpsert) -> dict[str, Any]:
        require_management_access(request)
        cfg = _config_for_management_write(request)
        updated = require_management_plane().upsert_global_schema(cfg, schema_id, body)
        return _masked(updated, project_global_schema(updated, schema_id, updated.global_schemas[schema_id]))

    @router.delete("/apim/management/schemas/{schema_id}")
    async def delete_global_schema(schema_id: str, request: Request) -> dict[str, Any]:
        require_management_access(request)
        cfg = _config_for_management_write(request)
        updated = require_management_plane().delete_global_schema(cfg, schema_id)
        return {"deleted": True, "schema_id": schema_id, "remaining": len(updated.global_schemas)}

    @router.delete("/apim/management/named-values/{named_value_id}")
    async def delete_named_value(named_value_id: str, request: Request) -> dict[str, Any]:
        require_management_access(request)
        cfg = _config_for_management_write(request)
        updated = require_management_plane().delete_named_value(cfg, named_value_id)
        return {"deleted": True, "named_value_id": named_value_id, "remaining": len(updated.named_values)}

    return router


def _build_versioning_router(*, require_management_plane: Callable[[], ManagementService]) -> APIRouter:  # noqa: C901 - one branch per route registered, not per decision; see docs/complexity.md
    """Routes for API version sets and reusable policy fragments."""
    router = APIRouter(route_class=ManagementRoute)

    @router.get("/apim/management/api-version-sets")
    async def list_api_version_sets(request: Request) -> list[dict[str, Any]]:
        require_management_access(request)
        cfg: GatewayConfig = request.app.state.gateway_config
        return _masked_each(
            cfg,
            (
                project_api_version_set(cfg, version_set_id, version_set)
                for version_set_id, version_set in cfg.api_version_sets.items()
            ),
        )

    @router.get("/apim/management/api-version-sets/{version_set_id}")
    async def get_api_version_set(version_set_id: str, request: Request) -> dict[str, Any]:
        require_management_access(request)
        cfg: GatewayConfig = request.app.state.gateway_config
        version_set = cfg.api_version_sets.get(version_set_id)
        if version_set is None:
            raise HTTPException(status_code=404, detail="API version set not found")
        return _masked(cfg, project_api_version_set(cfg, version_set_id, version_set))

    @router.put("/apim/management/api-version-sets/{version_set_id}")
    async def upsert_api_version_set(
        version_set_id: str, request: Request, body: ApiVersionSetUpsert
    ) -> dict[str, Any]:
        require_management_access(request)
        cfg = _config_for_management_write(request)
        updated = require_management_plane().upsert_api_version_set(cfg, version_set_id, body)
        return _masked(
            updated,
            project_api_version_set(updated, version_set_id, updated.api_version_sets[version_set_id]),
        )

    @router.delete("/apim/management/api-version-sets/{version_set_id}")
    async def delete_api_version_set(version_set_id: str, request: Request) -> dict[str, Any]:
        require_management_access(request)
        cfg = _config_for_management_write(request)
        updated = require_management_plane().delete_api_version_set(cfg, version_set_id)
        return {"deleted": True, "version_set_id": version_set_id, "remaining": len(updated.api_version_sets)}

    @router.get("/apim/management/policy-fragments")
    async def list_policy_fragments(request: Request) -> list[dict[str, Any]]:
        require_management_access(request)
        cfg: GatewayConfig = request.app.state.gateway_config
        return _masked_each(
            cfg, (project_policy_fragment(cfg, fragment_id, xml) for fragment_id, xml in cfg.policy_fragments.items())
        )

    @router.get("/apim/management/policy-fragments/{fragment_id}")
    async def get_policy_fragment(fragment_id: str, request: Request) -> dict[str, Any]:
        require_management_access(request)
        cfg: GatewayConfig = request.app.state.gateway_config
        xml = cfg.policy_fragments.get(fragment_id)
        if xml is None:
            raise HTTPException(status_code=404, detail="Policy fragment not found")
        return _masked(cfg, project_policy_fragment(cfg, fragment_id, xml))

    @router.put("/apim/management/policy-fragments/{fragment_id}")
    async def upsert_policy_fragment(fragment_id: str, request: Request, body: PolicyFragmentUpsert) -> dict[str, Any]:
        require_management_access(request)
        cfg = _config_for_management_write(request)
        updated = require_management_plane().upsert_policy_fragment(cfg, fragment_id, body.xml)
        return _masked(updated, project_policy_fragment(updated, fragment_id, updated.policy_fragments[fragment_id]))

    @router.delete("/apim/management/policy-fragments/{fragment_id}")
    async def delete_policy_fragment(fragment_id: str, request: Request) -> dict[str, Any]:
        require_management_access(request)
        cfg = _config_for_management_write(request)
        updated = require_management_plane().delete_policy_fragment(cfg, fragment_id)
        return {"deleted": True, "fragment_id": fragment_id, "remaining": len(updated.policy_fragments)}

    return router


def _build_workspaces_router(*, require_management_plane: Callable[[], ManagementService]) -> APIRouter:  # noqa: C901 - one branch per route registered, not per decision; see docs/complexity.md
    """Routes for workspaces and the workspace gateways that serve them.

    Creating, changing and deleting workspaces and gateways is a platform-team
    action, so a grant scoped to one workspace cannot do it.
    """
    router = APIRouter(route_class=ManagementRoute)

    def _workspace_or_404(cfg: GatewayConfig, workspace_id: str) -> Any:
        workspace = cfg.workspaces.get(workspace_id)
        if workspace is None:
            raise HTTPException(status_code=404, detail="Workspace not found")
        return workspace

    def _gateway_or_404(cfg: GatewayConfig, gateway_id: str) -> Any:
        gateway = cfg.workspace_gateways.get(gateway_id)
        if gateway is None:
            raise HTTPException(status_code=404, detail="Workspace gateway not found")
        return gateway

    @router.get("/apim/management/workspaces")
    async def list_workspaces(request: Request) -> list[dict[str, Any]]:
        require_management_access(request, global_only=True)
        cfg: GatewayConfig = request.app.state.gateway_config
        return [project_workspace(cfg, workspace_id, workspace) for workspace_id, workspace in cfg.workspaces.items()]

    @router.get("/apim/management/workspaces/{workspace_id}")
    async def get_workspace(workspace_id: str, request: Request) -> dict[str, Any]:
        require_management_access(request, global_only=True)
        cfg: GatewayConfig = request.app.state.gateway_config
        return project_workspace(cfg, workspace_id, _workspace_or_404(cfg, workspace_id))

    @router.put("/apim/management/workspaces/{workspace_id}")
    async def upsert_workspace(workspace_id: str, request: Request, body: WorkspaceUpsert) -> dict[str, Any]:
        require_management_access(request, global_only=True)
        cfg = _config_for_management_write(request)
        updated = require_management_plane().upsert_workspace(cfg, workspace_id, body)
        return project_workspace(updated, workspace_id, updated.workspaces[workspace_id])

    @router.delete("/apim/management/workspaces/{workspace_id}")
    async def delete_workspace(workspace_id: str, request: Request, delete_resources: bool = False) -> dict[str, Any]:
        require_management_access(request, global_only=True)
        cfg = _config_for_management_write(request)
        updated, removed = require_management_plane().delete_workspace(
            cfg, workspace_id, delete_resources=delete_resources
        )
        return {
            "deleted": True,
            "workspace_id": workspace_id,
            "deleted_resources": removed,
            "remaining": len(updated.workspaces),
        }

    @router.get("/apim/management/workspace-gateways")
    async def list_workspace_gateways(request: Request) -> list[dict[str, Any]]:
        require_management_access(request, global_only=True)
        cfg: GatewayConfig = request.app.state.gateway_config
        return [
            project_workspace_gateway(cfg, gateway_id, gateway)
            for gateway_id, gateway in cfg.workspace_gateways.items()
        ]

    @router.get("/apim/management/workspace-gateways/{gateway_id}")
    async def get_workspace_gateway(gateway_id: str, request: Request) -> dict[str, Any]:
        require_management_access(request, global_only=True)
        cfg: GatewayConfig = request.app.state.gateway_config
        return project_workspace_gateway(cfg, gateway_id, _gateway_or_404(cfg, gateway_id))

    @router.put("/apim/management/workspace-gateways/{gateway_id}")
    async def upsert_workspace_gateway(
        gateway_id: str, request: Request, body: WorkspaceGatewayUpsert
    ) -> dict[str, Any]:
        require_management_access(request, global_only=True)
        cfg = _config_for_management_write(request)
        updated = require_management_plane().upsert_workspace_gateway(cfg, gateway_id, body)
        return project_workspace_gateway(updated, gateway_id, updated.workspace_gateways[gateway_id])

    @router.delete("/apim/management/workspace-gateways/{gateway_id}")
    async def delete_workspace_gateway(gateway_id: str, request: Request) -> dict[str, Any]:
        require_management_access(request, global_only=True)
        cfg = _config_for_management_write(request)
        updated = require_management_plane().delete_workspace_gateway(cfg, gateway_id)
        return {"deleted": True, "gateway_id": gateway_id, "remaining": len(updated.workspace_gateways)}

    return router


def _build_identity_router(*, require_management_plane: Callable[[], ManagementService]) -> APIRouter:  # noqa: C901 - one branch per route registered, not per decision; see docs/complexity.md
    """Routes for users, groups and group membership."""
    router = APIRouter(route_class=ManagementRoute)

    @router.get("/apim/management/users")
    async def list_users(request: Request) -> list[dict[str, Any]]:
        require_management_access(request)
        cfg: GatewayConfig = request.app.state.gateway_config
        return _masked_each(cfg, (project_user(cfg, user_id, user) for user_id, user in cfg.users.items()))

    @router.get("/apim/management/users/{user_id}")
    async def get_user(user_id: str, request: Request) -> dict[str, Any]:
        require_management_access(request)
        cfg: GatewayConfig = request.app.state.gateway_config
        user = _get_user_or_404(cfg, user_id)
        return _masked(cfg, project_user(cfg, user_id, user))

    @router.put("/apim/management/users/{user_id}")
    async def upsert_user(user_id: str, request: Request, body: UserUpsert) -> dict[str, Any]:
        require_management_access(request)
        cfg = _config_for_management_write(request)
        updated = require_management_plane().upsert_user(cfg, user_id, body)
        user = _get_user_or_404(updated, user_id)
        return _masked(updated, project_user(updated, user_id, user))

    @router.delete("/apim/management/users/{user_id}")
    async def delete_user(user_id: str, request: Request) -> dict[str, Any]:
        require_management_access(request)
        cfg = _config_for_management_write(request)
        updated = require_management_plane().delete_user(cfg, user_id)
        return {"deleted": True, "user_id": user_id, "remaining": len(updated.users)}

    @router.get("/apim/management/groups")
    async def list_groups(request: Request) -> list[dict[str, Any]]:
        require_management_access(request)
        cfg: GatewayConfig = request.app.state.gateway_config
        return _masked_each(cfg, (project_group(cfg, group_id, group) for group_id, group in cfg.groups.items()))

    @router.get("/apim/management/groups/{group_id}/users")
    async def list_group_users(group_id: str, request: Request) -> list[dict[str, Any]]:
        require_management_access(request)
        cfg: GatewayConfig = request.app.state.gateway_config
        group = _get_group_or_404(cfg, group_id)
        return _masked_each(
            cfg,
            (
                project_group_user_link(cfg, group_id, user_id, _get_user_or_404(cfg, user_id))
                for user_id in group.users
            ),
        )

    @router.get("/apim/management/groups/{group_id}/users/{user_id}")
    async def get_group_user(group_id: str, user_id: str, request: Request) -> dict[str, Any]:
        require_management_access(request)
        cfg: GatewayConfig = request.app.state.gateway_config
        group = _get_group_or_404(cfg, group_id)
        if user_id not in group.users:
            raise HTTPException(status_code=404, detail="Group user link not found")
        return _masked(cfg, project_group_user_link(cfg, group_id, user_id, _get_user_or_404(cfg, user_id)))

    @router.put("/apim/management/groups/{group_id}/users/{user_id}")
    async def put_group_user(group_id: str, user_id: str, request: Request) -> dict[str, Any]:
        require_management_access(request)
        cfg = _config_for_management_write(request)
        updated = require_management_plane().link_group_user(cfg, group_id, user_id)
        return _masked(updated, project_group_user_link(updated, group_id, user_id, updated.users[user_id]))

    @router.delete("/apim/management/groups/{group_id}/users/{user_id}")
    async def delete_group_user(group_id: str, user_id: str, request: Request) -> dict[str, Any]:
        require_management_access(request)
        cfg = _config_for_management_write(request)
        require_management_plane().unlink_group_user(cfg, group_id, user_id)
        return {"deleted": True, "group_id": group_id, "user_id": user_id}

    @router.get("/apim/management/groups/{group_id}")
    async def get_group(group_id: str, request: Request) -> dict[str, Any]:
        require_management_access(request)
        cfg: GatewayConfig = request.app.state.gateway_config
        group = _get_group_or_404(cfg, group_id)
        return _masked(cfg, project_group(cfg, group_id, group))

    @router.put("/apim/management/groups/{group_id}")
    async def upsert_group(group_id: str, request: Request, body: GroupUpsert) -> dict[str, Any]:
        require_management_access(request)
        cfg = _config_for_management_write(request)
        updated = require_management_plane().upsert_group(cfg, group_id, body)
        group = _get_group_or_404(updated, group_id)
        return _masked(updated, project_group(updated, group_id, group))

    @router.delete("/apim/management/groups/{group_id}")
    async def delete_group(group_id: str, request: Request) -> dict[str, Any]:
        require_management_access(request)
        cfg = _config_for_management_write(request)
        updated = require_management_plane().delete_group(cfg, group_id)
        return {"deleted": True, "group_id": group_id, "remaining": len(updated.groups)}

    return router


def _build_imports_router(*, require_management_plane: Callable[[], ManagementService]) -> APIRouter:  # noqa: C901 - one branch per route registered, not per decision; see docs/complexity.md
    """Routes for bulk import of an OpenTofu state document."""
    router = APIRouter(route_class=ManagementRoute)

    @router.post("/apim/management/import/tofu-show")
    async def import_tofu_show_json(request: Request, tf: dict[str, Any]) -> dict:
        require_management_access(request)
        current = _config_for_management_write(request)
        result = require_management_plane().import_tofu_show(current, tf)
        imported = result.config
        return {
            "routes": len(imported.routes),
            "products": len(imported.products),
            "loggers": len(imported.loggers),
            "apim_diagnostics": len(imported.diagnostics),
            "groups": len(imported.groups),
            "tags": len(imported.tags),
            "subscriptions": len(imported.subscription.subscriptions),
            "apis": len(imported.apis),
            "api_revisions": sum(len(api.revisions) for api in imported.apis.values()),
            "api_releases": sum(len(api.releases) for api in imported.apis.values()),
            "diagnostics": [item.__dict__ for item in result.diagnostics],
        }

    return router


def build_management_router(
    *, require_management_plane: Callable[[], ManagementService], dependencies: Sequence[Any] | None = None
) -> APIRouter:
    """Compose the management plane from one router per resource area.

    Order matters and is asserted by tests/test_app_composition.py: these
    routes must all be registered ahead of the gateway catch-all, which would
    otherwise shadow every one of them.
    """
    router = APIRouter(route_class=ManagementRoute)
    for build in (
        _build_service_router,
        _build_apis_router,
        build_operation_authoring_router,
        _build_policy_router,
        _build_products_router,
        _build_subscriptions_router,
        build_email_notification_router,
        _build_portal_router,
        _build_infrastructure_router,
        _build_versioning_router,
        _build_identity_router,
        _build_workspaces_router,
        _build_imports_router,
    ):
        router.include_router(build(require_management_plane=require_management_plane), dependencies=dependencies)
    return router


_CURRENT_MANAGEMENT_PLANE: ContextVar[ManagementService | None] = ContextVar("apim_management_plane", default=None)
_SHARED_ROUTER_LOCK = threading.Lock()
_shared_router: APIRouter | None = None


def _current_management_plane() -> ManagementService:
    """The management service of the app handling this request, bound by `_bind_management_plane`."""
    manager = _CURRENT_MANAGEMENT_PLANE.get()
    if manager is None:
        raise HTTPException(status_code=500, detail="Management service not initialized")
    return manager


async def _bind_management_plane(request: Request) -> None:
    """Name the app's management service for the handler that runs next in this request's task.

    Async on purpose: a sync dependency would run in a thread with a copy of the context and the
    handler would never see the value. The handler's own thread (for a sync handler) copies the
    context after this has run.
    """
    _CURRENT_MANAGEMENT_PLANE.set(getattr(request.app.state, "management_plane", None))


def shared_management_router() -> APIRouter:
    """One management router for the whole process, built on first use.

    A router built per app cost about half of `create_app`: FastAPI makes a pydantic type adapter
    for every route's parameters and response, and builds them again when the router is included.
    Nothing in the router belongs to an app. The one thing its handlers took from the app, the
    management service, is bound per request by a dependency (`_bind_management_plane`), which
    reads it from `request.app.state`, so two apps in one process stay separate.
    """
    global _shared_router
    router = _shared_router
    if router is None:
        with _SHARED_ROUTER_LOCK:
            router = _shared_router
            if router is None:
                router = build_management_router(
                    require_management_plane=_current_management_plane,
                    dependencies=[Depends(_bind_management_plane)],
                )
                _shared_router = router
    return router
