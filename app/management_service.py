from __future__ import annotations

import datetime
import difflib
import hashlib
import json
import logging
import os
import secrets
import tempfile
import weakref
from collections.abc import Callable
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

from fastapi import HTTPException
from pydantic import ValidationError

from app.config import (
    DEFAULT_GLOBAL_POLICY_XML,
    MANAGED_GATEWAY_ID,
    ApiConfig,
    ApiReleaseConfig,
    ApiRevisionConfig,
    ApiVersioningScheme,
    ApiVersionSetConfig,
    BackendConfig,
    GatewayConfig,
    GlobalSchemaConfig,
    GroupConfig,
    NamedValueConfig,
    OperationConfig,
    ProductConfig,
    ProductState,
    Subscription,
    SubscriptionKeyPair,
    SubscriptionScope,
    TagConfig,
    UserConfig,
    WorkspaceConfig,
    WorkspaceGatewayConfig,
    load_config,
    validate_policy_config,
)
from app.effective_policy import (
    EMPTY_POLICY_XML,
    effective_policy_xml,
    policy_xml_documents_for_target,
)
from app.management_body import is_mask
from app.management_checks import (
    ResourceNotFound,
    check_api_path_is_free,
    check_api_values,
    check_backend,
    check_backend_url,
    check_name_is_free,
    check_named_value,
    check_operation_is_free,
    check_subscription_scope,
    check_subscription_state,
    check_user,
    refuse,
)
from app.named_values import validate_named_value_references
from app.policy import parse_policies_xml
from app.policy_catalogue import cors_refusal, crowded_backend_refusal, schema_refusal, scope_refusal, section_refusal
from app.policy_format import as_azure_returns
from app.policy_rawxml import parse_policy_xml
from app.resource_secrets import BACKEND_SECRETS, restore_secrets
from app.security import OIDCVerifier

_REVISION_METADATA_FIELDS = {"revisions", "releases"}
_NONCURRENT_REVISION_IMMUTABLE_FIELDS = {"name", "path", "protocols", "api_version", "version_description"}


def _api_revision_definition(api: ApiConfig) -> dict[str, Any]:
    return api.model_dump(mode="python", exclude=_REVISION_METADATA_FIELDS)


def _validated_revision_definition(definition: dict[str, Any]) -> dict[str, Any]:
    try:
        api = ApiConfig.model_validate({**definition, "revisions": {}, "releases": {}})
    except ValidationError as exc:
        raise HTTPException(status_code=400, detail=exc.errors()) from exc
    return api.model_dump(mode="python", exclude=_REVISION_METADATA_FIELDS)


def _ensure_initial_api_revision(api: ApiConfig) -> None:
    """As on Azure, every API has a current revision: revision 1 unless the API names another."""
    if api.revisions:
        return
    revision_id = api.revision or "1"
    api.revision = revision_id
    api.is_current = True
    if api.is_online is None:
        api.is_online = True
    api.revisions[revision_id] = ApiRevisionConfig(
        revision=revision_id,
        description=api.revision_description,
        is_current=True,
        is_online=api.is_online,
        source_api_id=api.source_api_id,
        definition=_api_revision_definition(api),
    )


def _sync_current_revision_definitions(cfg: GatewayConfig) -> None:
    """Keep the current revision URL aligned with direct edits to its API."""
    for api in cfg.apis.values():
        current_id = api.revision or next(
            (revision_id for revision_id, revision in api.revisions.items() if revision.is_current), None
        )
        current = api.revisions.get(current_id) if current_id else None
        if current is not None:
            current.definition = _api_revision_definition(api)


def _apply_revision_definition(api: ApiConfig, definition: dict[str, Any]) -> None:
    validated = ApiConfig.model_validate({**definition, "revisions": {}, "releases": {}})
    for field_name in ApiConfig.model_fields:
        # The API, not a revision of it, belongs to a workspace.
        if field_name not in _REVISION_METADATA_FIELDS | {"workspace"}:
            setattr(api, field_name, getattr(validated, field_name))


def copy_for_staging(cfg: GatewayConfig) -> GatewayConfig:
    """A deep copy that leaves out the routes materialised from APIs.

    `_prepare_config` rebuilds `routes` from `apis` whenever there are any, so those routes are about to
    be replaced; they were two thirds of the copy. A route whose API is not in `cfg.apis` (hand-authored,
    or left behind by an API this write removed) is kept: `_validate_open_product_associations` reads it.
    """
    if not cfg.apis:
        return cfg.model_copy(deep=True)
    unmaterialised = cfg.model_copy()  # shallow: its own field dict, the same field values
    unmaterialised.routes = [route for route in cfg.routes if route.api_id not in cfg.apis]
    return unmaterialised.model_copy(deep=True)


# Deep copies that a management handler made for itself, by id, until a write takes one over.
_PRIVATE_COPIES: dict[int, weakref.ref[GatewayConfig]] = {}


def private_copy_for_write(cfg: GatewayConfig) -> GatewayConfig:
    """A deep copy of `cfg` that its caller owns outright, and may hand to `persist_or_apply_config`.

    `persist_or_apply_config` copies what it is given so a rejected write leaves the caller's object, and
    the live configuration, as they were. A copy made here for one handler needs no second copy: nothing else
    holds it, and the handler hands it over and does not read it again. The write then takes it over, once.
    """
    copied = cfg.model_copy(deep=True)
    key = id(copied)
    _PRIVATE_COPIES[key] = weakref.ref(copied, lambda _, key=key: _PRIVATE_COPIES.pop(key, None))
    return copied


def _take_over_private_copy(cfg: GatewayConfig) -> bool:
    """Whether `cfg` came from `private_copy_for_write` and is still unclaimed. Claims it."""
    reference = _PRIVATE_COPIES.pop(id(cfg), None)
    return reference is not None and reference() is cfg


def _check_open_products(cfg: GatewayConfig, product_ids: set[str], scope: str) -> None:
    open_products = sorted(
        product_id
        for product_id in product_ids
        if product_id in cfg.products and not cfg.products[product_id].require_subscription
    )
    if len(open_products) > 1:
        raise ValueError(f"{scope} can belong to at most one open product; found {', '.join(open_products)}")


def _validate_open_product_associations(cfg: GatewayConfig) -> None:
    for api_id, api in cfg.apis.items():
        product_ids = set(api.products)
        for operation in api.operations.values():
            product_ids.update(operation.products or [])
        _check_open_products(cfg, product_ids, f"API {api_id}")
    for route in cfg.routes:
        if route.api_id in cfg.apis:
            continue
        _check_open_products(
            cfg, set(route.products) | ({route.product} if route.product else set()), f"Route {route.name}"
        )


logger = logging.getLogger("apim-simulator")


def owner_from_body(body: Any, existing: Any) -> str | None:
    """The workspace a write names, or the resource's current owner when it names none.

    A PUT that leaves out ``workspace`` keeps the resource where it is, so a
    client that does not know about workspaces cannot move a resource by accident.
    """
    fields_set = getattr(body, "model_fields_set", set())
    if "workspace" in fields_set:
        return getattr(body, "workspace", None)
    return getattr(existing, "workspace", None) if existing is not None else None


def _imported_subscription_required(body: Any, existing: ApiConfig | None) -> bool:
    """An import that does not say keeps an existing API's setting; a new API requires a subscription, as on Azure."""
    stated = getattr(body, "subscription_required", None)
    if stated is not None:
        return stated
    return existing.subscription_required if existing is not None else True


def _given_or_kept(body: Any, field: str, existing: Any) -> Any:
    """The body's value for ``field`` if it names it, even as null; else the stored one.

    A PUT that leaves a field out keeps it, so a client that manages a policy
    or tag link through its own route does not lose it when it updates the
    parent. A client that wants the field gone sends an explicit null.
    """
    if field in getattr(body, "model_fields_set", set()):
        return getattr(body, field)
    return getattr(existing, field, None) if existing is not None else None


def _policy_entity(cfg: GatewayConfig, source: str) -> str:
    """The Azure resource path of the policy a reference came from; other sources keep their own label."""
    if source.startswith("policy fragment "):
        return f"/policyfragments/{source.removeprefix('policy fragment ')}"
    if not source.startswith("policy at "):
        return source
    kind, _, name = source.removeprefix("policy at ").partition(" ")
    api_id, _, operation_id = name.partition(":")
    api = cfg.apis.get(api_id)
    revision = (api.revision if api is not None else None) or "1"
    paths = {
        "API": f"/apis/{api_id};rev={revision}/policies/policy",
        "operation": f"/apis/{api_id};rev={revision}/operations/{operation_id}/policies/policy",
        "product": f"/products/{name}/policies/policy",
        "gateway": "/policies/policy",
    }
    return paths.get(kind, source)


def placement_refusal(xml: str, scope: str) -> str | None:
    """Azure's refusal of a document for where its elements are, in the order a live service checks."""
    if _backend_policies(xml) > 1:
        return crowded_backend_refusal(xml)
    return scope_refusal(xml, scope) or section_refusal(xml)


def _backend_policies(xml: str) -> int:
    try:
        backend = parse_policy_xml(xml).find("backend")
    except ElementTree.ParseError:
        return 0
    return 0 if backend is None else len(backend)


# Policy scope names in management paths, as the catalogue names them. A raw route has no Azure scope.
_AZURE_SCOPES = {
    "gateway": "global",
    "workspace": "workspace",
    "product": "product",
    "api": "api",
    "operation": "operation",
}


def _refuse_duplicate_api_name(
    cfg: GatewayConfig, api_id: str, name: str, version_set: str | None, workspace: str | None
) -> None:
    """Refuse a display name another API already has, whatever its case.

    A live APIM answers 400 with this message (observed 2026-12-05). The
    versions of one version set share a name, as do the revisions of one API.
    """
    source = cfg.apis[api_id].source_api_id if api_id in cfg.apis else None
    for other_id, other in cfg.apis.items():
        if other_id == api_id or other.name.lower() != name.lower() or other.workspace != workspace:
            continue
        if version_set is not None and other.api_version_set == version_set:
            continue
        if api_id in {other.source_api_id, *other.revisions} or other_id == source:
            continue
        raise HTTPException(status_code=400, detail=f"API with specified name '{name}' already exists")


def _given_key(value: str | None) -> str | None:
    """A subscription key from a request body; the secret mask means "keep the stored key"."""
    return None if is_mask(value) else value


def _named_value_payload(existing: NamedValueConfig | None, changes: dict[str, Any]) -> dict[str, Any]:
    """The stored named value with `changes` applied; a literal value and a Key Vault reference exclude each other."""
    payload = {**(existing.model_dump(mode="json") if existing else {}), **changes}
    if changes.get("value_from_key_vault") is not None:
        payload["value"] = None
    elif changes.get("value") is not None:
        payload["value_from_key_vault"] = None
        if existing and existing.value_from_key_vault and "secret" not in changes:
            payload["secret"] = True
    return payload


def _unlink_product(cfg: GatewayConfig, product_id: str) -> None:
    """Drop a deleted product from every subscription, API, operation and route that lists it."""

    def without(items: list[str]) -> list[str]:
        return [item for item in items if item != product_id]

    for subscription in cfg.subscription.subscriptions.values():
        subscription.products = without(subscription.products)
    for api in cfg.apis.values():
        api.products = without(api.products)
        for operation in api.operations.values():
            operation.products = None if operation.products is None else without(operation.products)
    for route in cfg.routes:
        if route.product == product_id:
            route.product = None
        route.products = without(route.products)


class ManagementService:
    def __init__(
        self,
        *,
        app: Any,
        serialize_gateway_config: Callable[[GatewayConfig], str],
        build_oidc_verifiers: Callable[[GatewayConfig], dict[str, OIDCVerifier]],
    ) -> None:
        self.app = app
        self._serialize_gateway_config = serialize_gateway_config
        self._build_oidc_verifiers = build_oidc_verifiers
        self._saved_config_path: str | None = None
        self._saved_config_digest: str | None = None
        self._baseline: GatewayConfig | None = None

    def _prepare_config(self, cfg: GatewayConfig) -> tuple[GatewayConfig, dict[str, OIDCVerifier]]:
        from app.local_api_center import synchronize_api_center

        synchronize_api_center(cfg)
        for api in cfg.apis.values():
            _ensure_initial_api_revision(api)
        _sync_current_revision_definitions(cfg)
        cfg.routes = cfg.materialize_routes()
        validate_policy_config(cfg)
        return cfg, self._build_oidc_verifiers(cfg)

    def _publish_config(
        self,
        cfg: GatewayConfig,
        oidc_verifiers: dict[str, OIDCVerifier],
        *,
        clear_result_caches: bool,
    ) -> GatewayConfig:
        from app.security_monitoring import SecurityAuditSink

        current_sink = getattr(self.app.state, "security_audit_sink", None)
        if current_sink is None or current_sink.settings != cfg.security_observability:
            self.app.state.security_audit_sink = SecurityAuditSink(cfg.security_observability)
        self.app.state.gateway_config = cfg
        self.app.state.oidc_verifiers = oidc_verifiers
        self.app.state.policy_cache = {}
        if clear_result_caches:
            self.app.state.policy_response_cache = {}
            self.app.state.policy_value_cache = {}
        return cfg

    @staticmethod
    def _result_cache_inputs(cfg: GatewayConfig) -> tuple[Any, ...]:
        return (
            cfg.policies_xml,
            cfg.policies_xml_documents,
            cfg.policy_fragments,
            cfg.named_values,
            {key: value.policies_xml for key, value in cfg.products.items()},
            cfg.apis,
            cfg.routes,
            cfg.backends,
            cfg.workspaces,
            cfg.workspace_gateways,
        )

    def consume_saved_config_fingerprint(self, path: Path) -> bool:
        """Skip the watcher reload caused by this service's own atomic save."""
        if self._saved_config_path != str(path) or self._saved_config_digest is None:
            return False
        try:
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            return False
        if digest != self._saved_config_digest:
            return False
        self._saved_config_path = None
        self._saved_config_digest = None
        return True

    def reload_config(self) -> GatewayConfig:
        new_config = load_config()
        from app.security_governance import validate_governance_mutation

        validate_governance_mutation(self.app.state.gateway_config, new_config)
        new_config, oidc_verifiers = self._prepare_config(new_config)
        self._publish_config(new_config, oidc_verifiers, clear_result_caches=True)
        metrics = getattr(self.app.state, "gateway_metrics", None)
        if metrics is not None:
            metrics.config_reloads.add(1, {"result": "success"})
        logger.info(
            "config reloaded | routes=%d | origins=%s | anonymous=%s",
            len(new_config.routes),
            new_config.allowed_origins,
            new_config.allow_anonymous,
        )
        return new_config

    def remember_baseline(self, cfg: GatewayConfig) -> None:
        """Keep a private copy of the tenant document the process started with."""
        self._baseline = copy_for_staging(cfg)

    def reset_to_baseline(self) -> GatewayConfig:
        """Put the start-of-process tenant document back, as a management write would.

        It goes through persist_or_apply_config, so it is validated, honours
        delete locks, and is written to APIM_CONFIG_PATH when one is set: a
        later reload then reads the baseline, not the edits it replaced.
        """
        if self._baseline is None:
            raise HTTPException(status_code=500, detail="Reset not available")
        return self.persist_or_apply_config(self._baseline)

    def apply_runtime_config(self, cfg: GatewayConfig) -> GatewayConfig:
        from app.security_governance import validate_governance_mutation

        validate_governance_mutation(getattr(self.app.state, "gateway_config", None), cfg)
        prepared, oidc_verifiers = self._prepare_config(cfg)
        return self._publish_config(prepared, oidc_verifiers, clear_result_caches=True)

    def _write_config_atomically(self, path: Path, payload: str) -> None:
        """Write and fsync beside the target, then atomically replace it."""
        temporary_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", delete=False
            ) as temporary:
                temporary_path = temporary.name
                temporary.write(payload)
                temporary.flush()
                os.fsync(temporary.fileno())
            os.replace(temporary_path, path)
            temporary_path = None
        finally:
            if temporary_path is not None:
                try:
                    os.unlink(temporary_path)
                except FileNotFoundError:
                    pass

    @staticmethod
    def _stage(cfg: GatewayConfig) -> GatewayConfig:
        """What `copy_for_staging(cfg)` returns, taking `cfg` itself when it is a handler's private copy."""
        if not _take_over_private_copy(cfg):
            return copy_for_staging(cfg)
        if cfg.apis:
            # The same routes copy_for_staging keeps: the ones `_prepare_config` is not about to rebuild.
            cfg.routes = [route for route in cfg.routes if route.api_id not in cfg.apis]
        return cfg

    def persist_or_apply_config(self, cfg: GatewayConfig) -> GatewayConfig:
        from app.security_governance import validate_governance_mutation

        validate_governance_mutation(self.app.state.gateway_config, cfg)
        staged = self._stage(cfg)
        try:
            _validate_open_product_associations(staged)
            staged, oidc_verifiers = self._prepare_config(staged)
        except (ValueError, TypeError) as exc:
            raise HTTPException(status_code=400, detail=f"Invalid config update: {exc}") from exc
        config_path = os.getenv("APIM_CONFIG_PATH", "").strip()
        payload = self._serialize_gateway_config(staged) if config_path else None
        previous = getattr(self.app.state, "gateway_config", None)
        clear_result_caches = previous is None or self._result_cache_inputs(previous) != self._result_cache_inputs(
            staged
        )
        if config_path:
            self._saved_config_path = config_path
            self._saved_config_digest = hashlib.sha256((payload or "").encode("utf-8")).hexdigest()
            try:
                self._write_config_atomically(Path(config_path), payload or "")
            except OSError as exc:
                self._saved_config_path = None
                self._saved_config_digest = None
                raise HTTPException(status_code=500, detail="Unable to persist config update") from exc
            metrics = getattr(self.app.state, "gateway_metrics", None)
            if metrics is not None:
                metrics.config_reloads.add(1, {"result": "success"})
        self._publish_config(staged, oidc_verifiers, clear_result_caches=clear_result_caches)
        return staged

    def _refuse_while_referenced(self, cfg: GatewayConfig, kind: str, target: str, label: str) -> None:
        """400 listing each place that still uses the resource."""
        entities = self._entities_using(cfg, kind, target)
        if entities:
            raise refuse(f"{label} '{target}' is used by the following entities:\r\n{entities}")

    def _entities_using(self, cfg: GatewayConfig, kind: str, target: str) -> str:
        """A line for each user of a resource, policies by their resource path, in Azure's order."""
        from app.config_references import referrers

        # Every API's own policy comes before any operation's; fragments are already last.
        in_use_by = sorted(
            referrers(cfg, kind, target),
            key=lambda source: source.startswith(("policy at operation ", "policy fragment ")),
        )
        return "".join(_policy_entity(cfg, source) + "\r\n" for source in in_use_by)

    def upsert_product(self, cfg: GatewayConfig, product_id: str, body: Any) -> GatewayConfig:
        existing = cfg.products.get(product_id)
        # A save resets what the body leaves out, as on Azure. Links, the policy
        # and the workspace are saved through routes of their own.
        kept = {"name", "groups", "tags", "policies_xml", "workspace"}
        payload = existing.model_dump(mode="python", include=kept) if existing is not None else {}
        updates = body.model_dump(exclude_unset=True) if hasattr(body, "model_dump") else vars(body)
        try:
            product = ProductConfig.model_validate({"state": ProductState.NotPublished, **payload, **updates})
        except ValidationError as exc:
            raise HTTPException(status_code=400, detail=f"Invalid product configuration: {exc}") from exc
        cfg.products[product_id] = product
        check_name_is_free(cfg.products, product_id, product.name, "Product with the same name already exists")
        return self.persist_or_apply_config(cfg)

    def delete_product(
        self, cfg: GatewayConfig, product_id: str, *, delete_subscriptions: bool = False
    ) -> GatewayConfig:
        self._get_product_or_404(cfg, product_id)
        subscriptions = cfg.subscription.subscriptions
        if any(product_id in item.products for item in subscriptions.values()) and not delete_subscriptions:
            raise refuse(
                "Product cannot be deleted since it has existing subscriptions. Delete subscriptions before "
                "deleting the product or pass in deleteSubscriptions=true as query param"
            )
        # A subscription to other products as well, which Azure does not have, keeps those.
        cfg.subscription.subscriptions = {
            key: item for key, item in subscriptions.items() if set(item.products) != {product_id}
        }
        del cfg.products[product_id]
        _unlink_product(cfg, product_id)
        return self.persist_or_apply_config(cfg)

    def upsert_tag(self, cfg: GatewayConfig, tag_id: str, body: Any) -> GatewayConfig:
        cfg.tags[tag_id] = TagConfig(display_name=body.display_name or tag_id)
        return self.persist_or_apply_config(cfg)

    def delete_tag(self, cfg: GatewayConfig, tag_id: str) -> GatewayConfig:
        self._get_tag_or_404(cfg, tag_id)
        del cfg.tags[tag_id]
        for api in cfg.apis.values():
            self._unlink_list_item(api.tags, tag_id)
            for operation in api.operations.values():
                self._unlink_list_item(operation.tags, tag_id)
        for product in cfg.products.values():
            self._unlink_list_item(product.tags, tag_id)
        return self.persist_or_apply_config(cfg)

    def upsert_group(self, cfg: GatewayConfig, group_id: str, body: Any) -> GatewayConfig:
        existing = cfg.groups.get(group_id)
        check_name_is_free(cfg.groups, group_id, body.name, "Group with the same name already exists.")
        cfg.groups[group_id] = GroupConfig(
            id=group_id,
            name=body.name,
            description=body.description,
            external_id=body.external_id,
            type=body.type,
            users=existing.users if existing is not None else [],
        )
        return self.persist_or_apply_config(cfg)

    def delete_group(self, cfg: GatewayConfig, group_id: str) -> GatewayConfig:
        self._get_group_or_404(cfg, group_id)
        del cfg.groups[group_id]
        for product in cfg.products.values():
            self._unlink_list_item(product.groups, group_id)
        return self.persist_or_apply_config(cfg)

    def upsert_user(self, cfg: GatewayConfig, user_id: str, body: Any) -> GatewayConfig:
        first_name = body.first_name.strip() if body.first_name else None
        last_name = body.last_name.strip() if body.last_name else None
        check_user(cfg, user_id, body.email, first_name, last_name)
        full_name = " ".join(part for part in [first_name, last_name] if part).strip() or user_id
        cfg.users[user_id] = UserConfig(
            id=user_id,
            email=body.email,
            name=full_name,
            first_name=first_name,
            last_name=last_name,
            note=body.note,
            state=body.state,
            confirmation=body.confirmation,
        )
        return self.persist_or_apply_config(cfg)

    def delete_user(self, cfg: GatewayConfig, user_id: str) -> GatewayConfig:
        self._get_user_or_404(cfg, user_id)
        del cfg.users[user_id]
        for group in cfg.groups.values():
            self._unlink_list_item(group.users, user_id)
        return self.persist_or_apply_config(cfg)

    @staticmethod
    def _subscription_owner(cfg: GatewayConfig, body: Any) -> str | None:
        """The user a subscription is created for, as Azure's ownerId names one.

        A subscription with no owner has none: a live APIM gives its callers a
        null context.User, and refuses an owner it does not know (observed 2026-12-05).
        """
        owner = getattr(body, "owner_id", None)
        if owner is not None and owner not in cfg.users:
            raise HTTPException(status_code=400, detail="User not found")
        return owner

    def create_subscription(self, cfg: GatewayConfig, body: Any) -> GatewayConfig:
        # The table is keyed by config key, which a config file may set to something other than the ID.
        if self.find_subscription_by_id(cfg, body.id) is not None or body.id in cfg.subscription.subscriptions:
            raise HTTPException(status_code=409, detail="Subscription already exists")
        self._validate_product_id_conflict(body)
        self._check_scope(cfg, body)

        primary = _given_key(body.primary_key) or f"sub-{body.id}-primary"
        secondary = _given_key(body.secondary_key) or f"sub-{body.id}-secondary"
        try:
            cfg.subscription.subscriptions[body.id] = Subscription(
                id=body.id,
                name=body.name,
                keys=SubscriptionKeyPair(primary=primary, secondary=secondary),
                state=body.state,
                products=body.products if getattr(body, "product_id", None) is None else [body.product_id],
                scope=getattr(body, "scope", None),
                api_id=getattr(body, "api_id", None),
                all_apis=getattr(body, "all_apis", False),
                service_scoped=getattr(body, "service_scoped", False),
                created_by=self._subscription_owner(cfg, body),
                workspace=getattr(body, "workspace", None),
                created_date=datetime.datetime.now(datetime.UTC),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return self.persist_or_apply_config(cfg)

    def put_subscription(self, cfg: GatewayConfig, body: Any) -> GatewayConfig:
        """Create the subscription named by ``body.id``, or replace its settings.

        A replace keeps the subscription's keys unless the body sets them, and
        keeps the record of who created it.
        """
        entry = self.find_subscription_entry(cfg, body.id)
        if entry is None:
            return self.create_subscription(cfg, body)
        config_key, current = entry
        self._validate_product_id_conflict(body)
        self._check_scope(cfg, body)
        if "state" in getattr(body, "model_fields_set", set()):
            check_subscription_state(current.state, body.state)
        previous = current.model_copy(deep=True)
        try:
            replacement = Subscription(
                id=current.id,
                name=body.name,
                keys=SubscriptionKeyPair(
                    primary=_given_key(body.primary_key) or current.keys.primary,
                    secondary=_given_key(body.secondary_key) or current.keys.secondary,
                ),
                state=body.state,
                products=body.products if body.product_id is None else [body.product_id],
                scope=body.scope,
                api_id=body.api_id,
                all_apis=body.all_apis,
                service_scoped=body.service_scoped,
                created_by=(
                    self._subscription_owner(cfg, body)
                    if "owner_id" in getattr(body, "model_fields_set", set())
                    else current.created_by
                ),
                workspace=owner_from_body(body, current),
                created_date=current.created_date,
                start_date=current.start_date,
                end_date=current.end_date,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        cfg.subscription.subscriptions[config_key] = replacement
        updated = self.persist_or_apply_config(cfg)
        notification_runtime = getattr(self.app.state, "notification_runtime", None)
        if notification_runtime is not None:
            notification_runtime.subscription_state_changed(updated, previous, replacement)
        return updated

    @staticmethod
    def _check_scope(cfg: GatewayConfig, body: Any) -> None:
        product_id = getattr(body, "product_id", None)
        products = [product_id] if product_id is not None else getattr(body, "products", None) or []
        check_subscription_scope(cfg, products, getattr(body, "api_id", None))

    @staticmethod
    def _validate_product_id_conflict(body: Any) -> None:
        # A GET returns both, with product_id set when there is one product,
        # so a body that repeats them consistently is not a conflict.
        product_id, products = getattr(body, "product_id", None), getattr(body, "products", None)
        if product_id is not None and products and products != [product_id]:
            raise HTTPException(status_code=400, detail="product_id conflicts with products")

    @staticmethod
    def _subscription_scope_update(body: Any) -> dict[str, Any] | None:
        fields = ("products", "product_id", "scope", "api_id", "all_apis", "service_scoped")
        if not any(getattr(body, field, None) is not None for field in fields):
            return None
        values: dict[str, Any] = {
            "products": [],
            "scope": None,
            "api_id": None,
            "all_apis": False,
            "service_scoped": False,
        }
        # A product_id wins over products.
        for field in ("products", "product_id"):
            given = getattr(body, field, None)
            if given is not None:
                values["products"] = given if field == "products" else [given]
        values.update(
            {field: given for field in ("api_id", "scope") if (given := getattr(body, field, None)) is not None}
        )
        values.update({field: True for field in ("all_apis", "service_scoped") if getattr(body, field, None) is True})
        return values

    def update_subscription(self, cfg: GatewayConfig, subscription_id: str, body: Any) -> GatewayConfig:
        sub = self.find_subscription_by_id(cfg, subscription_id)
        if sub is None:
            raise ResourceNotFound("Subscription not found")
        previous = sub.model_copy(deep=True)

        if body.name is not None:
            sub.name = body.name
        if body.state is not None:
            check_subscription_state(sub.state, body.state)
            sub.state = body.state
        self._check_scope(cfg, body)
        self._validate_product_id_conflict(body)
        scope_values = self._subscription_scope_update(body)
        if scope_values is not None:
            try:
                replacement = Subscription.model_validate(
                    {
                        **sub.model_dump(mode="python"),
                        **scope_values,
                    }
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            sub.products = replacement.products
            sub.scope = replacement.scope
            sub.api_id = replacement.api_id
            sub.all_apis = replacement.all_apis
            sub.service_scoped = replacement.service_scoped
        updated = self.persist_or_apply_config(cfg)
        notification_runtime = getattr(self.app.state, "notification_runtime", None)
        current = self.find_subscription_by_id(updated, subscription_id)
        if notification_runtime is not None and current is not None:
            notification_runtime.subscription_state_changed(updated, previous, current)
        return updated

    def delete_subscription(self, cfg: GatewayConfig, subscription_id: str) -> GatewayConfig:
        entry = self.find_subscription_entry(cfg, subscription_id)
        if entry is None:
            raise ResourceNotFound("Subscription not found")
        config_key, _subscription = entry
        del cfg.subscription.subscriptions[config_key]
        return self.persist_or_apply_config(cfg)

    def rotate_subscription_key(
        self, cfg: GatewayConfig, subscription_id: str, key: str = "secondary"
    ) -> tuple[GatewayConfig, str]:
        sub = self.find_subscription_by_id(cfg, subscription_id)
        if sub is None:
            raise ResourceNotFound("Subscription not found")
        if key not in {"primary", "secondary"}:
            raise HTTPException(status_code=400, detail="Invalid key")

        new_key = secrets.token_hex(16)  # new each time, so the old key stops working
        if key == "primary":
            sub.keys.primary = new_key
        else:
            sub.keys.secondary = new_key
        return self.persist_or_apply_config(cfg), new_key

    def find_subscription_entry(self, cfg: GatewayConfig, subscription_id: str) -> tuple[str, Subscription] | None:
        return cfg.subscription.find_entry(subscription_id)

    def find_subscription_by_id(self, cfg: GatewayConfig, subscription_id: str) -> Subscription | None:
        return cfg.subscription.find_by_id(subscription_id)

    def require_api_authoring_mode(self, cfg: GatewayConfig) -> None:
        if not cfg.apis and cfg.routes:
            raise HTTPException(
                status_code=400,
                detail=(
                    "This simulator routes requests with legacy routes, so APIs cannot be changed here. "
                    "Started without APIM_CONFIG_PATH, it builds one /api route from environment variables. "
                    "Start it with APIM_CONFIG_PATH set to a config file without routes, such as "
                    "examples/new-instance/apim.json, then retry."
                ),
            )

    def validate_policy_xml(self, cfg: GatewayConfig, xml: str | None, *, scope: str | None = None) -> None:
        """Refuse a document the gateway could not run, or that its scope does not accept."""
        if xml is None:
            return
        refusal = None
        if scope is not None:
            refusal = placement_refusal(xml, scope) or schema_refusal(xml, cfg.global_schemas) or cors_refusal(xml)
        if refusal is not None:
            raise HTTPException(status_code=400, detail=refusal)
        try:
            parse_policies_xml(
                xml.strip() or EMPTY_POLICY_XML,
                policy_fragments=cfg.policy_fragments,
                gateway_config=cfg,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except HTTPException as exc:
            raise HTTPException(status_code=400, detail=exc.detail) from exc

    def validate_fragment_xml(self, cfg: GatewayConfig, xml: str) -> None:
        from app.policy_fragments import validate_fragment_xml

        try:
            validate_fragment_xml(xml)
            validate_named_value_references(xml, cfg)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    def coerce_api_versioning_scheme(self, raw: str) -> ApiVersioningScheme:
        normalized = (raw or "").strip().lower()
        mapping = {
            "header": ApiVersioningScheme.Header,
            "query": ApiVersioningScheme.Query,
            "segment": ApiVersioningScheme.Segment,
        }
        scheme = mapping.get(normalized)
        if scheme is None:
            raise HTTPException(status_code=400, detail="Unsupported API versioning scheme")
        return scheme

    def _api_scope(self, cfg: GatewayConfig, scope_name: str) -> Any:
        api = cfg.apis.get(scope_name)
        if api is None:
            raise HTTPException(status_code=404, detail="API policy scope not found")
        return api

    def _workspace_scope(self, cfg: GatewayConfig, scope_name: str) -> Any:
        workspace = cfg.workspaces.get(scope_name)
        if workspace is None:
            raise HTTPException(status_code=404, detail="Workspace policy scope not found")
        return workspace

    def _product_scope(self, cfg: GatewayConfig, scope_name: str) -> Any:
        product = cfg.products.get(scope_name)
        if product is None:
            raise HTTPException(status_code=404, detail="Product policy scope not found")
        return product

    def _operation_scope(self, cfg: GatewayConfig, scope_name: str) -> Any:
        api_name, sep, operation_name = scope_name.partition(":")
        if not sep:
            raise HTTPException(status_code=400, detail="Operation scope must use api:operation")
        operation = self._api_scope(cfg, api_name).operations.get(operation_name)
        if operation is None:
            raise HTTPException(status_code=404, detail="Operation policy scope not found")
        return operation

    def _route_scope(self, cfg: GatewayConfig, scope_name: str) -> Any:
        """Routes are only addressable in a config that declares no APIs.

        Where APIs exist the routes are derived from them, so writing policy to
        one would be silently discarded on the next materialisation.
        """
        if cfg.apis:
            raise HTTPException(status_code=400, detail="Route policy updates are unavailable for API-backed configs")
        for route in cfg.routes:
            if route.name == scope_name:
                return route
        raise HTTPException(status_code=404, detail="Route policy scope not found")

    def policy_scope_target(self, cfg: GatewayConfig, scope_type: str, scope_name: str) -> Any:
        """The object a policy document at this scope is attached to."""
        scope = scope_type.lower()
        if scope == "gateway":
            return cfg
        resolvers = {
            "api": self._api_scope,
            "workspace": self._workspace_scope,
            "product": self._product_scope,
            "operation": self._operation_scope,
            "route": self._route_scope,
        }
        resolver = resolvers.get(scope)
        if resolver is None:
            raise HTTPException(status_code=404, detail="Unsupported policy scope")
        return resolver(cfg, scope_name)

    def policy_xml_for_target(self, target: Any) -> str:
        documents = policy_xml_documents_for_target(target)
        if not documents and isinstance(target, GatewayConfig):
            # Reading then saving the implicit global document must preserve
            # the backend forwarding policy that runtime inheritance uses.
            return as_azure_returns(DEFAULT_GLOBAL_POLICY_XML)
        if len(documents) == 1:
            return as_azure_returns(documents[0])
        return as_azure_returns(effective_policy_xml(*([document] for document in documents)))

    def set_policy_xml(self, target: Any, xml: str) -> None:
        target.policies_xml = xml
        if hasattr(target, "policies_xml_documents"):
            target.policies_xml_documents = []

    def policy_etag(self, scope_name: str, target: Any) -> str:
        xml = target.policies_xml or None
        digest = hashlib.sha256()
        digest.update(scope_name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(b"\x01" if xml is not None else b"\x00")
        if xml is not None:
            digest.update(xml.encode("utf-8"))
        return f'"{digest.hexdigest()}"'

    def plan_api_policy(self, cfg: GatewayConfig, scope_name: str, xml: str) -> dict[str, str]:
        target = self._api_scope(cfg, scope_name)
        cleaned = xml.strip() or EMPTY_POLICY_XML
        self.validate_policy_xml(cfg, cleaned, scope="api")
        staged = cfg.model_copy(deep=True)
        self.set_policy_xml(self._api_scope(staged, scope_name), cleaned)
        try:
            validate_policy_config(staged)
        except (ValueError, TypeError) as exc:
            raise HTTPException(status_code=400, detail=f"Invalid config update: {exc}") from exc
        current = target.policies_xml or None
        diff = "\n".join(
            difflib.unified_diff(
                current.split("\n") if current is not None else [],
                cleaned.split("\n"),
                fromfile="current",
                tofile="proposed",
                lineterm="",
            )
        )
        return {
            "scope_type": "api",
            "scope_name": scope_name,
            "etag": self.policy_etag(scope_name, target),
            "diff": diff,
        }

    def put_policy(
        self, cfg: GatewayConfig, scope_type: str, scope_name: str, xml: str, *, if_match: str | None = None
    ) -> GatewayConfig:
        cleaned = xml.strip() or EMPTY_POLICY_XML
        target = self.policy_scope_target(cfg, scope_type, scope_name)
        if (
            scope_type.lower() == "api"
            and if_match is not None
            and if_match != "*"
            and if_match != self.policy_etag(scope_name, target)
        ):
            raise HTTPException(status_code=412, detail="The policy changed. Plan the change again before applying.")
        self.validate_policy_xml(cfg, cleaned, scope=_AZURE_SCOPES.get(scope_type.lower()))
        self.set_policy_xml(target, cleaned)
        return self.persist_or_apply_config(cfg)

    def delete_policy(
        self, cfg: GatewayConfig, scope_type: str, scope_name: str, *, if_match: str | None = None
    ) -> GatewayConfig:
        """Remove the policy at a scope, so the scope only inherits from its parent."""
        target = self.policy_scope_target(cfg, scope_type, scope_name)
        if (
            scope_type.lower() == "api"
            and if_match is not None
            and if_match != "*"
            and if_match != self.policy_etag(scope_name, target)
        ):
            raise HTTPException(status_code=412, detail="The policy changed. Plan the change again before applying.")
        target.policies_xml = None
        if hasattr(target, "policies_xml_documents"):
            target.policies_xml_documents = []
        return self.persist_or_apply_config(cfg)

    def import_api(
        self, cfg: GatewayConfig, api_id: str, body: Any, *, stage: bool = False
    ) -> tuple[GatewayConfig, Any]:
        self.require_api_authoring_mode(cfg)
        self.validate_policy_xml(cfg, body.policies_xml)
        from app.openapi_import import parse_api_import

        try:
            imported = parse_api_import(
                content_format=body.content_format,
                content_value=body.content_value,
                translate_required_query_parameters=body.translate_required_query_parameters,
                as_written=stage,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        existing = cfg.apis.get(api_id)
        upstream_base_url = (
            body.upstream_base_url if body.upstream_base_url is not None else (imported.upstream_base_url or "")
        )

        operations: dict[str, OperationConfig] = {}
        existing_operations = existing.operations if existing is not None else {}
        existing_ids = {operation_id.casefold(): operation_id for operation_id in existing_operations}
        used_operation_ids: set[str] = set()
        for imported_operation in imported.operations:
            matched_id = imported_operation.source_operation_id
            # As on Azure, an operation keeps its settings by its ID, else by its method and path.
            operation_id = existing_ids.get(imported_operation.name.casefold(), imported_operation.name)
            preserved = existing_operations.get(operation_id) or next(
                (
                    item
                    for item in existing_operations.values()
                    if item.method.upper() == imported_operation.method
                    and item.url_template.split("?", maxsplit=1)[0]
                    == imported_operation.url_template.split("?", maxsplit=1)[0]
                ),
                None,
            )
            if stage:
                operation_id = matched_id or imported_operation.name
            base_id = operation_id
            suffix = 1
            while operation_id.casefold() in used_operation_ids:
                tail = f"-{suffix}"
                operation_id = f"{base_id[:76].rstrip('-')}{tail}"
                suffix += 1
            operations[operation_id] = OperationConfig(
                name=imported_operation.display_name,
                method=imported_operation.method,
                url_template=imported_operation.url_template,
                description=imported_operation.description,
                upstream_base_url=preserved.upstream_base_url if preserved is not None else None,
                upstream_path_prefix=preserved.upstream_path_prefix if preserved is not None else None,
                backend=preserved.backend if preserved is not None else None,
                products=preserved.products if preserved is not None else None,
                api_version_set=preserved.api_version_set if preserved is not None else None,
                api_version=preserved.api_version if preserved is not None else None,
                subscription_header_names=preserved.subscription_header_names if preserved is not None else None,
                subscription_query_param_names=(
                    preserved.subscription_query_param_names if preserved is not None else None
                ),
                authz=preserved.authz if preserved is not None else None,
                policies_xml=preserved.policies_xml if preserved is not None else None,
                tags=preserved.tags if preserved is not None else [],
                template_parameters=imported_operation.template_parameters,
                request=imported_operation.request,
                responses=imported_operation.responses,
            )
            used_operation_ids.add(operation_id.casefold())

        cfg.apis[api_id] = ApiConfig(
            name=body.name or (existing.name if existing is not None else api_id),
            path=body.path or (existing.path if existing is not None else api_id),
            upstream_base_url=upstream_base_url,
            upstream_path_prefix=body.upstream_path_prefix,
            protocols=(
                body.protocols
                if body.protocols is not None
                else (existing.protocols if existing is not None else ["http", "https"])
            ),
            translate_required_query_parameters=body.translate_required_query_parameters,
            backend=body.backend if body.backend is not None else (existing.backend if existing is not None else None),
            products=body.products
            if body.products is not None
            else (existing.products if existing is not None else []),
            api_version_set=(
                body.api_version_set
                if body.api_version_set is not None
                else (existing.api_version_set if existing else None)
            ),
            api_version=body.api_version
            if body.api_version is not None
            else (existing.api_version if existing else None),
            revision=existing.revision if existing is not None else None,
            revision_description=existing.revision_description if existing is not None else None,
            version_description=existing.version_description if existing is not None else None,
            source_api_id=existing.source_api_id if existing is not None else None,
            is_current=existing.is_current if existing is not None else None,
            is_online=existing.is_online if existing is not None else None,
            subscription_required=_imported_subscription_required(body, existing),
            subscription_header_names=(
                body.subscription_header_names
                if body.subscription_header_names is not None
                else (existing.subscription_header_names if existing else None)
            ),
            subscription_query_param_names=(
                body.subscription_query_param_names
                if body.subscription_query_param_names is not None
                else (existing.subscription_query_param_names if existing else None)
            ),
            subscription_key_bearer=(
                getattr(body, "subscription_key_bearer", None)
                or (existing.subscription_key_bearer if existing else None)
            ),
            policies_xml=body.policies_xml
            if body.policies_xml is not None
            else (existing.policies_xml if existing else None),
            tags=existing.tags if existing is not None else [],
            operations=operations,
            schemas=imported.schemas,
            revisions=existing.revisions if existing is not None else {},
            releases=existing.releases if existing is not None else {},
            workspace=owner_from_body(body, existing),
        )
        return (cfg if stage else self.persist_or_apply_config(cfg)), imported

    def upsert_api(self, cfg: GatewayConfig, api_id: str, body: Any) -> GatewayConfig:
        self.require_api_authoring_mode(cfg)
        self.validate_policy_xml(cfg, body.policies_xml, scope="api")
        check_api_values(body.upstream_base_url, body.protocols)
        existing = cfg.apis.get(api_id)
        _refuse_duplicate_api_name(
            cfg, api_id, body.name or api_id, body.api_version_set, owner_from_body(body, existing)
        )
        api_config = ApiConfig(
            name=body.name or api_id,
            path=body.path,
            upstream_base_url=body.upstream_base_url,
            upstream_path_prefix=body.upstream_path_prefix,
            protocols=body.protocols,
            translate_required_query_parameters=body.translate_required_query_parameters,
            backend=body.backend,
            # Kept when omitted, so links made through /products/{id}/apis/{id}
            # survive an update to the API.
            products=_given_or_kept(body, "products", existing) or [],
            api_version_set=body.api_version_set,
            api_version=body.api_version,
            revision=existing.revision if existing is not None else None,
            revision_description=existing.revision_description if existing is not None else None,
            version_description=existing.version_description if existing is not None else None,
            source_api_id=existing.source_api_id if existing is not None else None,
            is_current=existing.is_current if existing is not None else None,
            is_online=existing.is_online if existing is not None else None,
            subscription_required=getattr(body, "subscription_required", True),
            subscription_header_names=body.subscription_header_names,
            subscription_query_param_names=body.subscription_query_param_names,
            subscription_key_bearer=getattr(body, "subscription_key_bearer", None),
            policies_xml=_given_or_kept(body, "policies_xml", existing),
            tags=existing.tags if existing is not None else [],
            operations=existing.operations if existing is not None else {},
            schemas=existing.schemas if existing is not None else {},
            revisions=existing.revisions if existing is not None else {},
            releases=existing.releases if existing is not None else {},
            gateways=(
                body.gateways
                if "gateways" in getattr(body, "model_fields_set", set())
                else (existing.gateways if existing is not None else None)
            ),
            workspace=owner_from_body(body, existing),
        )
        check_api_path_is_free(cfg, api_id, api_config)
        cfg.apis[api_id] = api_config
        return self.persist_or_apply_config(cfg)

    def delete_api(self, cfg: GatewayConfig, api_id: str) -> GatewayConfig:
        self.require_api_authoring_mode(cfg)
        self._get_api_or_404(cfg, api_id)
        del cfg.apis[api_id]
        for subscription in cfg.subscription.subscriptions.values():
            if subscription.api_id == api_id:
                # Kept with its keys but no scope, as a product subscription is
                # when its last product is deleted.
                subscription.api_id = None
                if subscription.scope == SubscriptionScope.Api:
                    subscription.scope = None
        # Materialized routes belong to the deleted catalog, not legacy input.
        if not cfg.apis:
            cfg.routes = []
        return self.persist_or_apply_config(cfg)

    def upsert_api_revision(self, cfg: GatewayConfig, api_id: str, revision_id: str, body: Any) -> GatewayConfig:
        self.require_api_authoring_mode(cfg)
        api = self._get_api_or_404(cfg, api_id)
        existing = api.revisions.get(revision_id)
        definition = (
            dict(existing.definition) if existing is not None and existing.definition else _api_revision_definition(api)
        )
        if body.definition is not None:
            definition.update(body.definition)
        definition["workspace"] = api.workspace
        current_id = api.revision or next(
            (candidate_id for candidate_id, candidate in api.revisions.items() if candidate.is_current), None
        )
        if current_id is not None and revision_id != current_id:
            changed_fields = [
                field for field in _NONCURRENT_REVISION_IMMUTABLE_FIELDS if definition.get(field) != getattr(api, field)
            ]
            if changed_fields:
                raise HTTPException(
                    status_code=400,
                    detail=f"Cannot change {', '.join(sorted(changed_fields))} on a non-current API revision",
                )
        # Validate the complete snapshot before storing it, so a malformed
        # revision cannot poison route materialization for every request.
        validated_definition = _validated_revision_definition(definition)
        validated_api = ApiConfig.model_validate({**validated_definition, "revisions": {}, "releases": {}})
        self.validate_policy_xml(cfg, validated_api.policies_xml)
        for operation in validated_api.operations.values():
            self.validate_policy_xml(cfg, operation.policies_xml)
        revision = ApiRevisionConfig(
            revision=revision_id,
            description=body.description
            if body.description is not None
            else (existing.description if existing else None),
            is_current=(
                body.is_current
                if body.is_current is not None
                else (
                    existing.is_current
                    if existing is not None and existing.is_current is not None
                    else revision_id == current_id
                )
            ),
            is_online=(
                body.is_online
                if body.is_online is not None
                else (existing.is_online if existing is not None and existing.is_online is not None else True)
            ),
            source_api_id=(
                body.source_api_id if body.source_api_id is not None else (existing.source_api_id if existing else None)
            ),
            definition=validated_definition,
        )
        api.revisions[revision_id] = revision
        if revision.is_current:
            self._set_current_revision(api, revision_id, revision)
        return self.persist_or_apply_config(cfg)

    def delete_api_revision(self, cfg: GatewayConfig, api_id: str, revision_id: str) -> GatewayConfig:
        self.require_api_authoring_mode(cfg)
        api = self._get_api_or_404(cfg, api_id)
        revision = self._get_api_revision_or_404(cfg, api_id, revision_id)
        if revision.is_current or api.revision == revision_id:
            raise refuse("Cannot delete the current revision of an API.")
        for release_id, release in api.releases.items():
            if release.revision == revision_id:
                raise HTTPException(
                    status_code=409,
                    detail=f"API revision is still referenced by release {release_id}",
                )
        del api.revisions[revision_id]
        return self.persist_or_apply_config(cfg)

    def upsert_api_release(self, cfg: GatewayConfig, api_id: str, release_id: str, body: Any) -> GatewayConfig:
        self.require_api_authoring_mode(cfg)
        api = self._get_api_or_404(cfg, api_id)
        if body.revision not in api.revisions:
            raise ResourceNotFound("API revision not found")
        existing = api.releases.get(release_id)
        api.releases[release_id] = ApiReleaseConfig(
            name=body.name or (existing.name if existing is not None else release_id),
            api_id=body.api_id or f"service/{cfg.service.name}/apis/{api_id};rev={body.revision}",
            notes=body.notes if body.notes is not None else (existing.notes if existing is not None else None),
            revision=body.revision,
        )
        # In APIM, creating a release is the operation that promotes the chosen
        # revision and optionally publishes its change-log note.
        self._set_current_revision(api, body.revision, api.revisions[body.revision])
        return self.persist_or_apply_config(cfg)

    def delete_api_release(self, cfg: GatewayConfig, api_id: str, release_id: str) -> GatewayConfig:
        self.require_api_authoring_mode(cfg)
        api = self._get_api_or_404(cfg, api_id)
        self._get_api_release_or_404(cfg, api_id, release_id)
        del api.releases[release_id]
        return self.persist_or_apply_config(cfg)

    def link_api_tag(self, cfg: GatewayConfig, api_id: str, tag_id: str) -> GatewayConfig:
        api = self._get_api_or_404(cfg, api_id)
        self._get_tag_or_404(cfg, tag_id)
        self._link_list_item(api.tags, tag_id)
        return self.persist_or_apply_config(cfg)

    def unlink_api_tag(self, cfg: GatewayConfig, api_id: str, tag_id: str) -> GatewayConfig:
        api = self._get_api_or_404(cfg, api_id)
        if not self._unlink_list_item(api.tags, tag_id):
            raise HTTPException(status_code=404, detail="API tag link not found")
        return self.persist_or_apply_config(cfg)

    def upsert_api_operation(self, cfg: GatewayConfig, api_id: str, operation_id: str, body: Any) -> GatewayConfig:
        self.require_api_authoring_mode(cfg)
        api = self._get_api_or_404(cfg, api_id)
        self.validate_policy_xml(cfg, body.policies_xml, scope="operation")
        existing = api.operations.get(operation_id)
        operation = OperationConfig(
            name=body.name or (existing.name if existing is not None else operation_id),
            method=body.method,
            url_template=body.url_template,
            description=_given_or_kept(body, "description", existing),
            upstream_base_url=body.upstream_base_url,
            upstream_path_prefix=body.upstream_path_prefix,
            backend=body.backend,
            products=body.products,
            api_version_set=body.api_version_set,
            api_version=body.api_version,
            subscription_header_names=body.subscription_header_names,
            subscription_query_param_names=body.subscription_query_param_names,
            authz=body.authz,
            policies_xml=_given_or_kept(body, "policies_xml", existing),
            tags=_given_or_kept(body, "tags", existing) or [],
            template_parameters=_given_or_kept(body, "template_parameters", existing) or [],
            request=_given_or_kept(body, "request", existing),
            responses=_given_or_kept(body, "responses", existing) or [],
        )
        check_operation_is_free(api, operation_id, operation)
        api.operations[operation_id] = operation
        return self.persist_or_apply_config(cfg)

    def delete_api_operation(self, cfg: GatewayConfig, api_id: str, operation_id: str) -> GatewayConfig:
        self.require_api_authoring_mode(cfg)
        api = self._get_api_or_404(cfg, api_id)
        self._get_operation_or_404(cfg, api_id, operation_id)
        del api.operations[operation_id]
        return self.persist_or_apply_config(cfg)

    def link_operation_tag(self, cfg: GatewayConfig, api_id: str, operation_id: str, tag_id: str) -> GatewayConfig:
        operation = self._get_operation_or_404(cfg, api_id, operation_id)
        self._get_tag_or_404(cfg, tag_id)
        self._link_list_item(operation.tags, tag_id)
        return self.persist_or_apply_config(cfg)

    def unlink_operation_tag(self, cfg: GatewayConfig, api_id: str, operation_id: str, tag_id: str) -> GatewayConfig:
        operation = self._get_operation_or_404(cfg, api_id, operation_id)
        if not self._unlink_list_item(operation.tags, tag_id):
            raise HTTPException(status_code=404, detail="Operation tag link not found")
        return self.persist_or_apply_config(cfg)

    def link_product_api(self, cfg: GatewayConfig, product_id: str, api_id: str) -> GatewayConfig:
        self.require_api_authoring_mode(cfg)
        self._get_product_or_404(cfg, product_id)
        api = self._get_api_or_404(cfg, api_id)
        self._link_list_item(api.products, product_id)
        return self.persist_or_apply_config(cfg)

    def get_product_api_link(self, cfg: GatewayConfig, product_id: str, api_id: str) -> None:
        self._get_product_or_404(cfg, product_id)
        api = self._get_api_or_404(cfg, api_id)
        if product_id not in api.products:
            raise ResourceNotFound("Product API link not found")

    def unlink_product_api(self, cfg: GatewayConfig, product_id: str, api_id: str) -> GatewayConfig:
        self.require_api_authoring_mode(cfg)
        self._get_product_or_404(cfg, product_id)
        api = self._get_api_or_404(cfg, api_id)
        if not self._unlink_list_item(api.products, product_id):
            raise ResourceNotFound("Product API link not found")
        return self.persist_or_apply_config(cfg)

    def link_product_group(self, cfg: GatewayConfig, product_id: str, group_id: str) -> GatewayConfig:
        product = self._get_product_or_404(cfg, product_id)
        self._get_group_or_404(cfg, group_id)
        self._link_list_item(product.groups, group_id)
        return self.persist_or_apply_config(cfg)

    def unlink_product_group(self, cfg: GatewayConfig, product_id: str, group_id: str) -> GatewayConfig:
        product = self._get_product_or_404(cfg, product_id)
        if not self._unlink_list_item(product.groups, group_id):
            raise HTTPException(status_code=404, detail="Product group link not found")
        return self.persist_or_apply_config(cfg)

    def link_product_tag(self, cfg: GatewayConfig, product_id: str, tag_id: str) -> GatewayConfig:
        product = self._get_product_or_404(cfg, product_id)
        self._get_tag_or_404(cfg, tag_id)
        self._link_list_item(product.tags, tag_id)
        return self.persist_or_apply_config(cfg)

    def unlink_product_tag(self, cfg: GatewayConfig, product_id: str, tag_id: str) -> GatewayConfig:
        product = self._get_product_or_404(cfg, product_id)
        if not self._unlink_list_item(product.tags, tag_id):
            raise HTTPException(status_code=404, detail="Product tag link not found")
        return self.persist_or_apply_config(cfg)

    def upsert_backend(self, cfg: GatewayConfig, backend_id: str, body: Any) -> GatewayConfig:
        existing = cfg.backends.get(backend_id)
        if hasattr(body, "model_fields_set"):
            check_backend(cfg, body)
        payload = body.model_dump(mode="json") if hasattr(body, "model_dump") else dict(body)
        payload["workspace"] = owner_from_body(body, existing)
        stored = existing.model_dump(mode="json") if existing is not None else {}
        # Certificate files and verification flags come from config; the
        # PUT body cannot set them, so it must not reset them either.
        for field in stored.keys() - payload.keys():
            payload[field] = stored[field]
        try:
            payload = restore_secrets(BACKEND_SECRETS, payload, stored)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"Invalid backend: {exc}") from exc
        # A config file may give a backend a URL with a query; it can still be edited.
        if existing is None or "?" not in existing.url:
            check_backend_url(payload.get("url") or "")
        cfg.backends[backend_id] = BackendConfig(**payload)
        return self.persist_or_apply_config(cfg)

    def delete_backend(self, cfg: GatewayConfig, backend_id: str) -> GatewayConfig:
        self._get_backend_or_404(cfg, backend_id)
        for pool_id, pool in cfg.backends.items():
            if any(member.backend_id == backend_id for member in pool.pool):
                raise refuse(
                    f"Backend Entity '{backend_id}' is referenced in Backend Pool '{pool_id}' and cannot be deleted."
                )
        self._refuse_while_referenced(cfg, "backend", backend_id, "Backend")
        del cfg.backends[backend_id]
        return self.persist_or_apply_config(cfg)

    def upsert_named_value(self, cfg: GatewayConfig, named_value_id: str, body: Any) -> GatewayConfig:
        changes = body.model_dump(mode="json", exclude_unset=True) if hasattr(body, "model_dump") else dict(body)
        from app.named_values import rename_named_value_references

        existing = cfg.named_values.get(named_value_id)
        if existing is not None and existing.secret and is_mask(changes.get("value")):
            # A GET masks secret values; sending the mask back keeps the secret.
            del changes["value"]
        payload = _named_value_payload(existing, changes)
        new_name = payload.get("display_name") or (existing.display_name if existing else None) or named_value_id
        for identifier, entry in cfg.named_values.items():
            if identifier != named_value_id and new_name in {identifier, entry.display_name}:
                raise HTTPException(status_code=400, detail="Named value display name is already in use")
        payload["display_name"] = new_name
        check_named_value(new_name, changes.get("value"))
        old_name = (existing.display_name or named_value_id) if existing else new_name
        cfg.named_values[named_value_id] = NamedValueConfig(**payload)
        if old_name != new_name:
            cfg = rename_named_value_references(cfg, old_name, new_name)
        return self.persist_or_apply_config(cfg)

    def upsert_global_schema(self, cfg: GatewayConfig, schema_id: str, body: GlobalSchemaConfig) -> GatewayConfig:
        if body.type == "json":
            try:
                json.loads(body.value)
            except json.JSONDecodeError as exc:
                raise HTTPException(status_code=400, detail=f"Global schema {schema_id} is not valid JSON") from exc
        cfg.global_schemas[schema_id] = GlobalSchemaConfig(**body.model_dump(mode="json"))
        return self.persist_or_apply_config(cfg)

    def delete_global_schema(self, cfg: GatewayConfig, schema_id: str) -> GatewayConfig:
        if schema_id not in cfg.global_schemas:
            raise ResourceNotFound("Global schema not found")
        entities = self._entities_using(cfg, "global_schema", schema_id)
        if entities:
            raise refuse(f"The schema is being used by one or more policies.\r\n{entities}")
        del cfg.global_schemas[schema_id]
        return self.persist_or_apply_config(cfg)

    def delete_named_value(self, cfg: GatewayConfig, named_value_id: str) -> GatewayConfig:
        self._get_named_value_or_404(cfg, named_value_id)
        self._refuse_while_referenced(cfg, "named_value", named_value_id, "The Api Management Property")
        del cfg.named_values[named_value_id]
        return self.persist_or_apply_config(cfg)

    def upsert_api_version_set(self, cfg: GatewayConfig, version_set_id: str, body: Any) -> GatewayConfig:
        self.require_api_authoring_mode(cfg)
        scheme = self.coerce_api_versioning_scheme(body.versioning_scheme)
        if scheme == ApiVersioningScheme.Header and not body.version_header_name:
            raise refuse("'versionHeaderName' should not be empty.")
        if scheme == ApiVersioningScheme.Query and not body.version_query_name:
            raise refuse("'versionQueryName' should not be empty.")
        cfg.api_version_sets[version_set_id] = ApiVersionSetConfig(
            display_name=body.display_name,
            description=body.description,
            versioning_scheme=scheme,
            version_header_name=body.version_header_name,
            version_query_name=body.version_query_name,
        )
        return self.persist_or_apply_config(cfg)

    def delete_api_version_set(self, cfg: GatewayConfig, version_set_id: str) -> GatewayConfig:
        from app.config_references import referrers

        self.require_api_authoring_mode(cfg)
        version_set = cfg.api_version_sets.get(version_set_id)
        if version_set is None:
            raise ResourceNotFound("API version set not found")
        if referrers(cfg, "api_version_set", version_set_id):
            raise refuse("VersionSet cannot be deleted since it has existing APIs.")
        del cfg.api_version_sets[version_set_id]
        return self.persist_or_apply_config(cfg)

    def upsert_policy_fragment(self, cfg: GatewayConfig, fragment_id: str, xml: str) -> GatewayConfig:
        self.validate_fragment_xml(cfg, xml)
        cfg.policy_fragments[fragment_id] = xml
        return self.persist_or_apply_config(cfg)

    def delete_policy_fragment(self, cfg: GatewayConfig, fragment_id: str) -> GatewayConfig:
        if fragment_id not in cfg.policy_fragments:
            raise ResourceNotFound("Policy fragment not found")
        from app.config_references import referrers

        in_use_by = referrers(cfg, "policy_fragment", fragment_id)
        if in_use_by:
            # Azure answers 400 and lists each policy by its resource path (observed 2026-12-05).
            entities = "".join(_policy_entity(cfg, source) + "\r\n" for source in in_use_by)
            detail = f"The Policy Fragment '{fragment_id}' is used by the following entities:\r\n{entities}"
            raise HTTPException(status_code=400, detail=detail)
        del cfg.policy_fragments[fragment_id]
        return self.persist_or_apply_config(cfg)

    def upsert_workspace(self, cfg: GatewayConfig, workspace_id: str, body: Any) -> GatewayConfig:
        if workspace_id == MANAGED_GATEWAY_ID:
            raise HTTPException(status_code=400, detail=f"Workspace ID {MANAGED_GATEWAY_ID} is reserved")
        existing = cfg.workspaces.get(workspace_id)
        payload = existing.model_dump(mode="python") if existing is not None else {}
        for key, value in body.model_dump(exclude_unset=True).items():
            # An explicit null clears the field back to its default.
            if value is None:
                payload.pop(key, None)
            else:
                payload[key] = value
        try:
            cfg.workspaces[workspace_id] = WorkspaceConfig.model_validate(payload)
        except ValidationError as exc:
            raise HTTPException(status_code=400, detail=f"Invalid workspace configuration: {exc}") from exc
        return self.persist_or_apply_config(cfg)

    def delete_workspace(
        self, cfg: GatewayConfig, workspace_id: str, *, delete_resources: bool = False
    ) -> tuple[GatewayConfig, dict[str, list[str]]]:
        """Remove a workspace; with ``delete_resources`` also everything it owns.

        Azure's portal deletes a workspace's child resources with it. Here that
        is opt-in, and without it a workspace that still owns resources is a 409.
        """
        from app.workspaces import workspace_resources

        if workspace_id not in cfg.workspaces:
            raise HTTPException(status_code=404, detail="Workspace not found")
        owned = workspace_resources(cfg, workspace_id)
        if any(owned.values()) and not delete_resources:
            summary = ", ".join(f"{len(ids)} {kind.replace('_', ' ')}" for kind, ids in owned.items() if ids)
            raise HTTPException(
                status_code=409,
                detail=f"Workspace still owns {summary}. Delete them first or pass delete_resources=true.",
            )
        stores: dict[str, dict[str, Any]] = {
            "apis": cfg.apis,
            "products": cfg.products,
            "named_values": cfg.named_values,
            "backends": cfg.backends,
            "policy_fragments": cfg.policy_fragments,
        }
        for kind, store in stores.items():
            for resource_id in owned[kind]:
                store.pop(resource_id, None)
        cfg.subscription.subscriptions = {
            key: item for key, item in cfg.subscription.subscriptions.items() if item.workspace != workspace_id
        }
        del cfg.workspaces[workspace_id]
        if not cfg.apis:
            cfg.routes = []
        return self.persist_or_apply_config(cfg), owned

    def upsert_workspace_gateway(self, cfg: GatewayConfig, gateway_id: str, body: Any) -> GatewayConfig:
        payload = body.model_dump(mode="python") if hasattr(body, "model_dump") else dict(body)
        try:
            cfg.workspace_gateways[gateway_id] = WorkspaceGatewayConfig.model_validate(payload)
        except ValidationError as exc:
            raise HTTPException(status_code=400, detail=f"Invalid workspace gateway configuration: {exc}") from exc
        return self.persist_or_apply_config(cfg)

    def delete_workspace_gateway(self, cfg: GatewayConfig, gateway_id: str) -> GatewayConfig:
        if gateway_id not in cfg.workspace_gateways:
            raise HTTPException(status_code=404, detail="Workspace gateway not found")
        users = sorted(key for key, item in cfg.workspaces.items() if gateway_id in item.gateways)
        if users:
            raise HTTPException(
                status_code=409,
                detail=f"Workspace gateway still serves workspaces: {', '.join(users)}",
            )
        del cfg.workspace_gateways[gateway_id]
        return self.persist_or_apply_config(cfg)

    def link_group_user(self, cfg: GatewayConfig, group_id: str, user_id: str) -> GatewayConfig:
        group = self._get_group_or_404(cfg, group_id)
        self._get_user_or_404(cfg, user_id)
        self._link_list_item(group.users, user_id)
        return self.persist_or_apply_config(cfg)

    def unlink_group_user(self, cfg: GatewayConfig, group_id: str, user_id: str) -> GatewayConfig:
        group = self._get_group_or_404(cfg, group_id)
        if not self._unlink_list_item(group.users, user_id):
            raise HTTPException(status_code=404, detail="Group user link not found")
        return self.persist_or_apply_config(cfg)

    def import_tofu_show(self, current: GatewayConfig, tf: dict[str, Any]) -> Any:
        from app.terraform_import import import_from_tofu_show_json

        try:
            result = import_from_tofu_show_json(tf)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        imported = result.config
        imported.allowed_origins = current.allowed_origins
        imported.allow_anonymous = current.allow_anonymous
        imported.oidc = current.oidc
        imported.oidc_providers = current.oidc_providers
        imported.trace_enabled = current.trace_enabled
        for field in (
            "trace_allow_unauthenticated",
            "network_security",
            "certificates",
            "workload_identity",
            "control_plane",
            "secret_storage",
            "security_governance",
            "security_ingress",
            "security_observability",
            "portal",
            "local_messaging",
            "notification_recipients",
            "email_templates",
            "email_settings",
        ):
            setattr(imported, field, getattr(current.model_copy(deep=True), field))
        imported.policy_fragments = current.policy_fragments
        imported_client_certificate_mode = imported.client_certificate.mode
        imported.client_certificate = current.client_certificate.model_copy(deep=True)
        if imported_client_certificate_mode.value != "disabled":
            imported.client_certificate.mode = imported_client_certificate_mode
        if not result.service_imported:
            imported.service = current.service
        self.apply_runtime_config(imported)
        self.app.state.cache = {}
        self.app.state.policy_cache = {}
        self.app.state.policy_response_cache = {}
        self.app.state.policy_value_cache = {}
        self.app.state.rate_limit_store = {}
        self.app.state.quota_store = {}
        self.app.state.trace_store = {}
        return result

    def _get_api_or_404(self, cfg: GatewayConfig, api_id: str) -> ApiConfig:
        api = cfg.apis.get(api_id)
        if api is None:
            raise ResourceNotFound("API not found")
        return api

    def _get_operation_or_404(self, cfg: GatewayConfig, api_id: str, operation_id: str) -> OperationConfig:
        operation = self._get_api_or_404(cfg, api_id).operations.get(operation_id)
        if operation is None:
            raise ResourceNotFound("Operation not found")
        return operation

    def _get_api_revision_or_404(self, cfg: GatewayConfig, api_id: str, revision_id: str) -> ApiRevisionConfig:
        revision = self._get_api_or_404(cfg, api_id).revisions.get(revision_id)
        if revision is None:
            raise ResourceNotFound("API revision not found")
        return revision

    def _get_api_release_or_404(self, cfg: GatewayConfig, api_id: str, release_id: str):
        release = self._get_api_or_404(cfg, api_id).releases.get(release_id)
        if release is None:
            raise ResourceNotFound("API release not found")
        return release

    def _get_backend_or_404(self, cfg: GatewayConfig, backend_id: str) -> BackendConfig:
        backend = cfg.backends.get(backend_id)
        if backend is None:
            raise ResourceNotFound("Backend not found")
        return backend

    def _get_named_value_or_404(self, cfg: GatewayConfig, named_value_id: str) -> NamedValueConfig:
        named_value = cfg.named_values.get(named_value_id)
        if named_value is None:
            raise ResourceNotFound("Named value not found")
        return named_value

    def _set_current_revision(self, api: ApiConfig, revision_id: str, revision: ApiRevisionConfig) -> None:
        definition = _validated_revision_definition(revision.definition or _api_revision_definition(api))
        _apply_revision_definition(api, definition)
        for candidate_id, candidate in api.revisions.items():
            candidate.is_current = candidate_id == revision_id
        revision.is_current = True
        api.revision = revision_id
        api.revision_description = revision.description
        api.source_api_id = revision.source_api_id
        api.is_current = True
        api.is_online = revision.is_online

    @staticmethod
    def _link_list_item(values: list[str], item_id: str) -> bool:
        if item_id in values:
            return False
        values.append(item_id)
        return True

    def _get_product_or_404(self, cfg: GatewayConfig, product_id: str) -> ProductConfig:
        product = cfg.products.get(product_id)
        if product is None:
            raise ResourceNotFound("Product not found")
        return product

    def _get_group_or_404(self, cfg: GatewayConfig, group_id: str) -> GroupConfig:
        group = cfg.groups.get(group_id)
        if group is None:
            raise ResourceNotFound("Group not found")
        return group

    def _get_user_or_404(self, cfg: GatewayConfig, user_id: str) -> UserConfig:
        user = cfg.users.get(user_id)
        if user is None:
            raise ResourceNotFound("User not found")
        return user

    def _get_tag_or_404(self, cfg: GatewayConfig, tag_id: str) -> TagConfig:
        tag = cfg.tags.get(tag_id)
        if tag is None:
            raise ResourceNotFound("Tag not found")
        return tag

    @staticmethod
    def _unlink_list_item(values: list[str], item_id: str) -> bool:
        if item_id not in values:
            return False
        values[:] = [item for item in values if item != item_id]
        return True
