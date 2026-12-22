from __future__ import annotations

import datetime
import gc
import json
import os
import re
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal, Self
from urllib.parse import parse_qsl, urlsplit

from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError, model_validator
from pydantic_core import PydanticUndefined

from app.certificate_security import TLSCertificateConfig
from app.control_plane import ControlPlaneConfig, LocalClientConfig, PortalIdentityConfig
from app.graphql_resolvers import GraphQLApiConfig
from app.llm_tokens import LlmTokenizer
from app.local_api_center import ApiCenterState
from app.local_monitoring import MonitoringConfig
from app.messaging_config import LocalMessagingConfig
from app.network_security import NetworkSecurityConfig
from app.portal_customization import PortalContentConfig
from app.secret_storage import SecretStorageConfig, decrypt_config
from app.security_settings import SecurityGovernanceConfig, SecurityIngressConfig, SecurityObservabilityConfig
from app.throttling_config import RateLimitSettings
from app.urls import http_url
from app.workload_identity import WorkloadIdentityConfig

# APIM creates this global backend policy when no global policy document exists.
# https://learn.microsoft.com/en-us/azure/api-management/set-edit-policies
DEFAULT_GLOBAL_POLICY_XML = "<policies><backend><forward-request /></backend></policies>"


# Exact types that deepcopy returns unchanged. An exact-type test, not isinstance: a subclass may carry state.
_ATOMIC_TYPES = frozenset({str, int, float, bool, type(None), bytes})


def _deepcopy_list(value: list[Any], memo: dict[int, Any]) -> list[Any]:
    found = memo.get(id(value))
    if found is not None:
        return found
    items: list[Any] = []
    memo[id(value)] = items
    append = items.append
    for item in value:
        append(item if type(item) in _ATOMIC_TYPES else _deepcopy_value(item, memo))
    return items


def _deepcopy_dict(value: dict[Any, Any], memo: dict[int, Any]) -> dict[Any, Any]:
    found = memo.get(id(value))
    if found is not None:
        return found
    entries: dict[Any, Any] = {}
    memo[id(value)] = entries
    for key, item in value.items():
        if type(key) not in _ATOMIC_TYPES:
            key = _deepcopy_value(key, memo)
        entries[key] = item if type(item) in _ATOMIC_TYPES else _deepcopy_value(item, memo)
    return entries


def _deepcopy_value(value: Any, memo: dict[int, Any]) -> Any:
    """copy.deepcopy for one field value, without its per-call overhead for the common types.

    A list or dict is registered in `memo` before its items are copied and looked up there first, as
    copy.deepcopy does, so a list held by two fields (a route and its API) is still one list in the copy.
    Anything else, a nested model included, goes to copy.deepcopy itself.
    """
    kind = type(value)
    if kind in _ATOMIC_TYPES:
        return value
    if kind is list:
        return _deepcopy_list(value, memo)
    if kind is dict:
        return _deepcopy_dict(value, memo)
    return deepcopy(value, memo)


@contextmanager
def collection_paused() -> Generator[None]:
    """Hold off the cyclic garbage collector while one large structure is built or copied.

    A copy of a 1,000-API configuration allocates several hundred thousand containers. The collector runs
    after every couple of thousand of them, and about every hundredth run is a full pass over everything the
    process holds, the configuration being copied among it: roughly half of the copy's time. The copy makes
    no reference cycles of its own, so nothing is left uncollected that a later pass will not find. The
    collector is put back only if it was on when this started; a thread that finds it already off leaves it
    off for whoever turned it off.
    """
    was_enabled = gc.isenabled()
    if was_enabled:
        gc.disable()
    try:
        yield
    finally:
        if was_enabled:
            gc.enable()


class _FastDeepCopyModel(BaseModel):
    """A model whose deep copy equals pydantic's, made without copy.deepcopy's work for each str and None.

    A configuration of n operations holds about n RouteConfig, n OperationConfig and n/10 ApiConfig, each with
    a dozen mostly-atomic fields, and every management write copies the lot twice.
    """

    def __deepcopy__(self, memo: dict[int, Any] | None = None) -> Self:
        if memo is None:
            memo = {}
        cls = type(self)
        clone = cls.__new__(cls)
        source = self.__dict__
        fields = source.copy()
        for name, value in source.items():
            if type(value) not in _ATOMIC_TYPES:
                fields[name] = _deepcopy_value(value, memo)
        object.__setattr__(clone, "__dict__", fields)
        # copy.deepcopy(None) and copy.copy(set) return what these do, without a call through its dispatch.
        extra = self.__pydantic_extra__
        object.__setattr__(clone, "__pydantic_extra__", None if extra is None else deepcopy(extra, memo))
        object.__setattr__(clone, "__pydantic_fields_set__", self.__pydantic_fields_set__.copy())
        private = getattr(self, "__pydantic_private__", None)
        object.__setattr__(
            clone,
            "__pydantic_private__",
            None
            if private is None
            else deepcopy({k: v for k, v in private.items() if v is not PydanticUndefined}, memo),
        )
        return clone


class ApiVersioningScheme(StrEnum):
    Header = "Header"
    Query = "Query"
    Segment = "Segment"


class ApiVersionSetConfig(_FastDeepCopyModel):
    # Mirrors the ARM shape for Microsoft.ApiManagement/service/api-version-sets.
    # https://learn.microsoft.com/en-us/azure/templates/microsoft.apimanagement/service/api-version-sets
    display_name: str
    description: str | None = None
    versioning_scheme: ApiVersioningScheme
    version_header_name: str | None = None
    version_query_name: str | None = None

    def model_post_init(self, __context: Any) -> None:
        if self.versioning_scheme == ApiVersioningScheme.Header and not self.version_header_name:
            raise ValueError("version_header_name is required when versioning_scheme=Header")
        if self.versioning_scheme == ApiVersioningScheme.Query and not self.version_query_name:
            raise ValueError("version_query_name is required when versioning_scheme=Query")


class ServiceMetadataConfig(_FastDeepCopyModel):
    name: str = "apim-simulator"
    display_name: str = "Local APIM Simulator"
    region: str = "local"
    public_network_access_enabled: bool | None = None
    virtual_network_type: str | None = None
    hostname_configurations: list[ServiceHostnameConfiguration] = Field(default_factory=list)


class ServiceHostnameConfiguration(_FastDeepCopyModel):
    type: str
    host_name: str
    negotiate_client_certificate: bool = False
    default_ssl_binding: bool = False


class HeaderCondition(_FastDeepCopyModel):
    header: str
    starts_with: str | None = None
    equals: str | None = None

    def matches(self, headers: Any) -> bool:
        value = headers.get(self.header)
        if value is None:
            return False
        if self.equals is not None:
            return value == self.equals
        if self.starts_with is not None:
            return value.startswith(self.starts_with)
        return False


class SubscriptionIdentity(_FastDeepCopyModel):
    id: str
    name: str


class SubscriptionKeyPair(_FastDeepCopyModel):
    primary: str
    secondary: str


class SubscriptionState(StrEnum):
    Active = "active"
    Suspended = "suspended"
    Cancelled = "cancelled"
    Submitted = "submitted"
    Rejected = "rejected"
    Expired = "expired"


class SubscriptionScope(StrEnum):
    Product = "product"
    Api = "api"
    AllApis = "all-apis"
    Service = "service"


class Subscription(_FastDeepCopyModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    name: str
    keys: SubscriptionKeyPair
    state: SubscriptionState = SubscriptionState.Active
    # APIM documents these scope categories, but not a local JSON schema for
    # representing them. The simulator keeps product scope backward compatible
    # and makes the other scopes explicit fields.
    products: list[str] = Field(default_factory=list)
    scope: SubscriptionScope | None = None
    api_id: str | None = None
    all_apis: bool = False
    # The built-in APIM all-access subscription is never created implicitly.
    service_scoped: bool = False
    created_by: str | None = None
    workspace: str | None = Field(default=None, exclude_if=lambda value: value is None, repr=False)
    # What context.Subscription reports; the gateway enforces none of them.
    created_date: datetime.datetime | None = Field(default=None, exclude_if=lambda value: value is None, repr=False)
    start_date: datetime.datetime | None = Field(default=None, exclude_if=lambda value: value is None, repr=False)
    end_date: datetime.datetime | None = Field(default=None, exclude_if=lambda value: value is None, repr=False)

    def _selected_scopes(self) -> list[SubscriptionScope]:
        selectors: list[SubscriptionScope] = []
        if self.products:
            selectors.append(SubscriptionScope.Product)
        if self.api_id:
            selectors.append(SubscriptionScope.Api)
        if self.all_apis:
            selectors.append(SubscriptionScope.AllApis)
        if self.service_scoped:
            selectors.append(SubscriptionScope.Service)
        return selectors

    def _validate_explicit_scope(self) -> None:
        if self.scope == SubscriptionScope.Product and not self.products:
            raise ValueError("product subscription scope requires products")
        if self.scope == SubscriptionScope.Api and not self.api_id:
            raise ValueError("api subscription scope requires api_id")
        if self.scope == SubscriptionScope.AllApis:
            self.all_apis = True
        if self.scope == SubscriptionScope.Service:
            self.service_scoped = True

    @model_validator(mode="after")
    def _validate_scope(self) -> Subscription:
        selected = self._selected_scopes()
        if len(selected) > 1:
            raise ValueError("subscription scope fields are mutually exclusive")
        if self.scope is None:
            if selected:
                self.scope = selected[0]
            return self
        if selected and selected[0] != self.scope:
            raise ValueError("subscription scope conflicts with its scope fields")
        self._validate_explicit_scope()
        return self

    @property
    def scope_kind(self) -> SubscriptionScope | None:
        return self.scope

    def identity(self) -> SubscriptionIdentity:
        return SubscriptionIdentity(id=self.id, name=self.name)


class SubscriptionConfig(_FastDeepCopyModel):
    model_config = ConfigDict(extra="forbid")

    required: bool = True
    header_names: list[str] = Field(default_factory=lambda: ["Ocp-Apim-Subscription-Key"])
    query_param_names: list[str] = Field(default_factory=lambda: ["subscription-key"])
    # Back-compat/simple mode: direct map of key -> identity
    keys: dict[str, SubscriptionIdentity] = Field(default_factory=dict)
    # APIM-style: subscriptions are named containers, each with 2 keys
    subscriptions: dict[str, Subscription] = Field(default_factory=dict)
    bypass: list[HeaderCondition] = Field(default_factory=list)

    def find_entry(self, subscription_id: str) -> tuple[str, Subscription] | None:
        for config_key, sub in self.subscriptions.items():
            if sub.id == subscription_id:
                return config_key, sub
        return None

    def find_by_id(self, subscription_id: str) -> Subscription | None:
        entry = self.find_entry(subscription_id)
        return entry[1] if entry is not None else None

    def lookup_subscription_by_key(self, key: str) -> Subscription | None:
        for sub in self.subscriptions.values():
            if key == sub.keys.primary or key == sub.keys.secondary:
                return sub
        return None

    def lookup_identity_by_key(self, key: str) -> SubscriptionIdentity | None:
        identity = self.keys.get(key)
        if identity is not None:
            return identity
        sub = self.lookup_subscription_by_key(key)
        return sub.identity() if sub is not None else None


class OIDCConfig(_FastDeepCopyModel):
    issuer: str
    audience: str
    jwks_uri: str | None = None
    jwks: dict[str, Any] | None = None
    ca_file: str | None = None


class PortalConfig(_FastDeepCopyModel):
    enabled: bool = False
    user_header: str = "X-Apim-Portal-User"
    identity: PortalIdentityConfig = Field(default_factory=PortalIdentityConfig)


class NotificationRecipientConfig(_FastDeepCopyModel):
    emails: list[str] = Field(default_factory=list)
    users: list[str] = Field(default_factory=list)


class EmailTemplateConfig(_FastDeepCopyModel):
    subject: str
    body: str


class EmailSettingsConfig(_FastDeepCopyModel):
    administrator_email: str | None = None
    organization_name: str = "Local APIM Simulator"
    originating_email: str = "no-reply@localhost"
    developer_portal_url: str = "http://localhost:8000/apim/portal"


class ClientCertificateMode(StrEnum):
    """Maps to Azure APIM client certificate settings.

    - disabled: No client cert required (default)
    - optional: Client cert accepted but not required (negotiate_client_certificate=true)
    - required: Client cert required for all requests (client_certificate_enabled=true, Consumption SKU)
    """

    Disabled = "disabled"
    Optional = "optional"
    Required = "required"


class TrustedClientCertificateConfig(_FastDeepCopyModel):
    """A trusted client CA or leaf certificate for mTLS validation."""

    name: str
    subject: str | None = None
    issuer: str | None = None
    thumbprint: str | None = None


class ClientCertificateConfig(_FastDeepCopyModel):
    """Client certificate (mTLS) settings for the gateway.

    Maps to Azure APIM settings:
    - client_certificate_enabled (Consumption SKU): requires client cert
    - negotiate_client_certificate (hostname_configuration): optional client cert

    When running behind a TLS-terminating proxy (nginx, envoy, AppGW), the proxy
    forwards cert details via headers:
    - X-Client-Cert-Subject: CN=client,O=org
    - X-Client-Cert-Issuer: CN=ca,O=org
    - X-Client-Cert-Thumbprint: SHA1 fingerprint
    - X-Client-Cert: Base64-encoded DER or PEM

    Secure mode accepts certificate bytes only from actual TLS or an attested
    trusted proxy, derives claims, and validates its CA/CRL. Header claim
    simulation requires allow_simulated_headers explicitly enabled.
    """

    mode: ClientCertificateMode = ClientCertificateMode.Disabled
    allow_simulated_headers: bool = False
    ca_file: str | None = None
    crl_file: str | None = None
    trusted_certificates: list[TrustedClientCertificateConfig] = Field(default_factory=list)
    # Header names (configurable to match your proxy)
    subject_header: str = "X-Client-Cert-Subject"
    issuer_header: str = "X-Client-Cert-Issuer"
    thumbprint_header: str = "X-Client-Cert-Thumbprint"
    cert_header: str = "X-Client-Cert"


class RouteAuthzConfig(_FastDeepCopyModel):
    required_scopes: list[str] = Field(default_factory=list)
    required_roles: list[str] = Field(default_factory=list)
    required_claims: dict[str, str] = Field(default_factory=dict)


class OperationExampleConfig(_FastDeepCopyModel):
    name: str
    summary: str | None = None
    description: str | None = None
    value: Any | None = None
    external_value: str | None = None
    value_format: Literal["auto", "json"] = Field(default="auto", repr=False, exclude_if=lambda value: value == "auto")


class OperationParameterConfig(_FastDeepCopyModel):
    name: str
    required: bool
    type: str
    description: str | None = None
    default_value: str | None = None
    values: list[str] = Field(default_factory=list)
    examples: list[OperationExampleConfig] = Field(default_factory=list)
    schema_id: str | None = None
    type_name: str | None = None


class OperationRepresentationConfig(_FastDeepCopyModel):
    content_type: str
    form_parameters: list[OperationParameterConfig] = Field(default_factory=list)
    examples: list[OperationExampleConfig] = Field(default_factory=list)
    schema_id: str | None = None
    type_name: str | None = None


class OperationRequestMetadataConfig(_FastDeepCopyModel):
    description: str | None = None
    headers: list[OperationParameterConfig] = Field(default_factory=list)
    query_parameters: list[OperationParameterConfig] = Field(default_factory=list)
    representations: list[OperationRepresentationConfig] = Field(default_factory=list)


class OperationResponseMetadataConfig(_FastDeepCopyModel):
    status_code: int | Literal["default"]
    description: str | None = None
    headers: list[OperationParameterConfig] = Field(default_factory=list)
    representations: list[OperationRepresentationConfig] = Field(default_factory=list)


class ApiSchemaConfig(_FastDeepCopyModel):
    content_type: str
    value: str | None = None
    definitions: dict[str, Any] = Field(default_factory=dict)
    components: dict[str, Any] = Field(default_factory=dict)


class GlobalSchemaConfig(_FastDeepCopyModel):
    """A service-level schema (APIM's /schemas collection).

    validate-content names these with schema-id; the whole document is the schema,
    and schema-ref may select a node inside it.
    """

    type: Literal["json", "xml"] = "json"
    value: str
    description: str | None = None


class ApiRevisionConfig(_FastDeepCopyModel):
    revision: str
    description: str | None = None
    is_current: bool | None = None
    is_online: bool | None = None
    source_api_id: str | None = None
    # Snapshot of the routable API definition. The enclosing ApiConfig owns the
    # currently published definition; each revision owns its independently
    # editable copy here.
    definition: dict[str, Any] = Field(default_factory=dict)


class ApiReleaseConfig(_FastDeepCopyModel):
    name: str
    api_id: str | None = None
    notes: str | None = None
    revision: str | None = None


class KeyVaultNamedValueConfig(_FastDeepCopyModel):
    secret_id: str
    identity_client_id: str | None = None


class NamedValueConfig(_FastDeepCopyModel):
    display_name: str | None = Field(default=None, min_length=1)
    value: str | None = None
    secret: bool = False
    value_from_key_vault: KeyVaultNamedValueConfig | None = None
    workspace: str | None = Field(default=None, exclude_if=lambda value: value is None, repr=False)


class LoggerApplicationInsightsConfig(_FastDeepCopyModel):
    connection_string: str | None = None
    instrumentation_key: str | None = None


class LoggerEventHubConfig(_FastDeepCopyModel):
    name: str
    connection_string: str | None = None
    endpoint_uri: str | None = None
    user_assigned_identity_client_id: str | None = None


class LoggerConfig(_FastDeepCopyModel):
    logger_type: str = "custom"
    description: str | None = None
    buffered: bool = True
    resource_id: str | None = None
    application_insights: LoggerApplicationInsightsConfig | None = None
    eventhub: LoggerEventHubConfig | None = None


class DiagnosticMaskingRuleConfig(_FastDeepCopyModel):
    mode: str
    value: str


class DiagnosticDataMaskingConfig(_FastDeepCopyModel):
    query_params: list[DiagnosticMaskingRuleConfig] = Field(default_factory=list)
    headers: list[DiagnosticMaskingRuleConfig] = Field(default_factory=list)


class DiagnosticHttpMessageConfig(_FastDeepCopyModel):
    body_bytes: int | None = None
    headers_to_log: list[str] = Field(default_factory=list)
    data_masking: DiagnosticDataMaskingConfig | None = None


class DiagnosticConfig(_FastDeepCopyModel):
    identifier: str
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
    # Set for an API-scope diagnostic, which replaces the service-scope one for that API.
    api_id: str | None = None


class UserIdentityConfig(_FastDeepCopyModel):
    provider: str
    id: str


class UserConfig(_FastDeepCopyModel):
    id: str
    email: str | None = None
    name: str | None = None
    first_name: str | None = None
    last_name: str | None = None
    note: str | None = None
    state: str | None = None
    confirmation: str | None = None
    # What context.User reports.
    registration_date: datetime.datetime | None = Field(
        default=None, exclude_if=lambda value: value is None, repr=False
    )
    identities: list[UserIdentityConfig] = Field(default_factory=list, exclude_if=lambda value: not value, repr=False)


class GroupConfig(_FastDeepCopyModel):
    id: str
    name: str
    description: str | None = None
    external_id: str | None = None
    type: str = "custom"
    users: list[str] = Field(default_factory=list)


class TagConfig(_FastDeepCopyModel):
    display_name: str


class ProductState(StrEnum):
    Published = "published"
    NotPublished = "not_published"


class ProductConfig(_FastDeepCopyModel):
    name: str
    description: str | None = None
    # Azure defaults new products to notPublished; config-authored products
    # default to published so existing configs keep working unchanged.
    state: ProductState = ProductState.Published
    require_subscription: bool = True
    approval_required: bool = False
    subscriptions_limit: int | None = Field(default=None, ge=1)
    terms: str | None = None
    groups: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    policies_xml: str | None = None
    workspace: str | None = Field(default=None, exclude_if=lambda value: value is None, repr=False)

    @model_validator(mode="after")
    def _approval_requires_subscription(self) -> ProductConfig:
        if self.approval_required and not self.require_subscription:
            raise ValueError("approval_required is only valid when require_subscription is true")
        return self


class BackendPoolMemberConfig(_FastDeepCopyModel):
    # Mirrors Microsoft.ApiManagement/service/backends pool.services entries.
    backend_id: str
    weight: int = 1
    priority: int = 1

    @model_validator(mode="before")
    @classmethod
    def _map_arm_id(cls, value: Any) -> Any:
        if isinstance(value, dict) and "backend_id" not in value and value.get("id"):
            backend_id = str(value["id"]).rstrip("/").rsplit("/", 1)[-1]
            return {**value, "backend_id": backend_id}
        return value


class BackendCodeRange(_FastDeepCopyModel):
    """Inclusive HTTP status range used by a backend failure condition."""

    min: int
    max: int


def _duration_seconds(value: Any) -> Any:
    if not isinstance(value, str) or not value.upper().startswith("PT"):
        return value
    match = re.fullmatch(
        r"PT(?:(?P<hours>\d+(?:\.\d+)?)H)?(?:(?P<minutes>\d+(?:\.\d+)?)M)?(?:(?P<seconds>\d+(?:\.\d+)?)S)?",
        value.upper(),
    )
    if match is None:
        return value
    return (
        float(match.group("hours") or 0) * 3600
        + float(match.group("minutes") or 0) * 60
        + float(match.group("seconds") or 0)
    )


class BackendSessionIdConfig(_FastDeepCopyModel):
    """Cookie source used for backend-pool session awareness."""

    source: str = "Cookie"
    name: str

    @model_validator(mode="after")
    def _cookie_only(self) -> BackendSessionIdConfig:
        if self.source.casefold() != "cookie":
            raise ValueError("backend pool session affinity only supports Cookie source")
        return self


class BackendSessionAffinityConfig(_FastDeepCopyModel):
    """APIM's pool sessionAffinity.sessionId configuration."""

    session_id: BackendSessionIdConfig

    @model_validator(mode="before")
    @classmethod
    def _map_arm_session_id(cls, value: Any) -> Any:
        if isinstance(value, dict) and "session_id" not in value and value.get("sessionId"):
            return {**value, "session_id": value["sessionId"]}
        return value


class BackendCircuitBreakerConfig(_FastDeepCopyModel):
    # The rule's name, which an open circuit's error gives.
    name: str | None = None
    # Adapted from the ARM backend circuitBreaker.rules shape: trip after
    # failure_count errors inside interval_seconds, stay open for
    # trip_duration_seconds.
    failure_count: int = 3
    # ARM failureCondition.percentage: trips at failures/calls >= this share in
    # the interval, with no minimum sample; 0 never trips (2026-12-11).
    failure_percentage: float | None = None
    interval_seconds: float = 60.0
    trip_duration_seconds: float = 30.0
    status_code_ranges: list[BackendCodeRange] = Field(default_factory=list)
    error_reasons: list[str] = Field(default_factory=list)
    accept_retry_after: bool = False
    # Legacy exact statuses remain supported and are used when no ranges exist.
    error_statuses: list[int] = Field(default_factory=lambda: [500, 502, 503, 504])
    # How many ARM rules the source gave, for the management save checks; None for the native shape.
    rule_count: int | None = Field(default=None, exclude=True, repr=False)

    @model_validator(mode="before")
    @classmethod
    def _map_arm_rule(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        mapped = _first_arm_rule(value)
        failure = mapped.get("failureCondition") or mapped.get("failure_condition")
        if isinstance(failure, dict):
            mapped = {**failure, **mapped}
        aliases = {
            "count": "failure_count",
            "percentage": "failure_percentage",
            "trip_threshold": "failure_count",
            "interval": "interval_seconds",
            "trip_duration": "trip_duration_seconds",
            "tripDuration": "trip_duration_seconds",
            "statusCodeRanges": "status_code_ranges",
            "errorReasons": "error_reasons",
            "acceptRetryAfter": "accept_retry_after",
        }
        for source, target in aliases.items():
            if target not in mapped and source in mapped:
                mapped[target] = mapped[source]
        if "interval_seconds" in mapped:
            mapped["interval_seconds"] = _duration_seconds(mapped["interval_seconds"])
        if "trip_duration_seconds" in mapped:
            mapped["trip_duration_seconds"] = _duration_seconds(mapped["trip_duration_seconds"])
        return mapped


class BackendConfig(_FastDeepCopyModel):
    url: str = ""
    description: str | None = None
    type: str = "single"  # single|pool
    pool: list[BackendPoolMemberConfig] = Field(default_factory=list)
    session_affinity: BackendSessionAffinityConfig | None = None
    circuit_breaker: BackendCircuitBreakerConfig | None = None
    auth_type: str = "none"  # none|basic|managed_identity|client_certificate
    basic_username: str | None = None
    basic_password: str | None = None
    managed_identity_resource: str | None = None
    authorization_scheme: str | None = None
    authorization_parameter: str | None = None
    header_credentials: dict[str, str] = Field(default_factory=dict)
    # A name may carry several values, sent as repeated parameters (as Azure's credentials.query does).
    query_credentials: dict[str, str | list[str]] = Field(default_factory=dict)
    client_certificate_thumbprints: list[str] = Field(default_factory=list)
    ca_file: str | None = None
    crl_file: str | None = None
    client_certificate_file: str | None = None
    client_certificate_key_file: str | None = None
    allow_simulated_certificate: bool = False
    verify_certificate_chain: bool = True
    verify_certificate_name: bool = True
    workspace: str | None = Field(default=None, exclude_if=lambda value: value is None, repr=False)

    @model_validator(mode="before")
    @classmethod
    def _map_arm_pool(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        mapped = dict(value)
        if "circuit_breaker" not in mapped and mapped.get("circuitBreaker") is not None:
            mapped["circuit_breaker"] = mapped["circuitBreaker"]
        pool = mapped.get("pool")
        if isinstance(pool, dict):
            if "session_affinity" not in mapped and pool.get("sessionAffinity") is not None:
                mapped["session_affinity"] = pool["sessionAffinity"]
            mapped["pool"] = pool.get("services") or pool.get("members") or []
        return mapped

    @model_validator(mode="after")
    def _validate_backend_shape(self) -> BackendConfig:
        backend_type = (self.type or "single").lower()
        if backend_type == "pool":
            if not self.pool:
                raise ValueError("pool backends require at least one pool member")
        elif not self.url:
            raise ValueError("url is required for non-pool backends")
        return self


@dataclass(frozen=True)
class RouteMatch:
    parameters: dict[str, str]
    precedence: tuple[int, ...]
    query_parameters: frozenset[str] = frozenset()


_TEMPLATE_PARAMETER = re.compile(r"^\{(\*?[^{}]+)\}$")


def _normalize_path(path: str) -> str:
    value = path or "/"
    if not value.startswith("/"):
        value = "/" + value
    return value.rstrip("/") or "/"


@lru_cache(maxsize=1024)
def _path_segments(path: str) -> tuple[str, ...]:
    normalized = _normalize_path(path)
    return () if normalized == "/" else tuple(normalized.lstrip("/").split("/"))


# Both template helpers below are pure functions of template text and return
# immutable values, so one parse serves every request. Like _path_segments,
# the caps bound entry count, not bytes.
@lru_cache(maxsize=1024)
def _template_parts(url_template: str) -> tuple[str, tuple[tuple[str, str], ...]]:
    value = (url_template or "").strip()
    if not value.startswith("/"):
        value = "/" + value
    parsed = urlsplit(value)
    path = parsed.path or "/"
    return path, tuple(parse_qsl(parsed.query, keep_blank_values=True))


@lru_cache(maxsize=1024)
def _template_parameter(segment: str) -> tuple[str, bool] | None:
    if segment == "*":
        return "*", True
    match = _TEMPLATE_PARAMETER.fullmatch(segment)
    if match is None:
        return None
    value = match.group(1)
    wildcard = value.startswith("*")
    name = value[1:] if wildcard else value
    return (name, wildcard) if name else None


def _match_nonwildcard_segment(expected: str, actual: str) -> tuple[str | None, int] | None:
    parameter = _template_parameter(expected)
    if parameter:
        return (parameter[0], 2) if actual else None
    if expected.casefold() != actual.casefold():
        return None
    return None, 3


def _first_arm_rule(value: dict[str, Any]) -> dict[str, Any]:
    rules = value.get("rules")
    mapped = dict(rules[0]) if isinstance(rules, list) and rules and isinstance(rules[0], dict) else dict(value)
    if isinstance(rules, list):
        mapped["rule_count"] = len(rules)
    return mapped


def _match_segments(template: Sequence[str], request: Sequence[str]) -> tuple[dict[str, str], tuple[int, ...]] | None:
    parameters: dict[str, str] = {}
    precedence: list[int] = []

    for index, expected in enumerate(template):
        parameter = _template_parameter(expected)
        if parameter and parameter[1]:
            if index != len(template) - 1:
                return None
            parameters[parameter[0]] = "/".join(request[index:])
            precedence.append(1)
            return parameters, tuple(precedence)
        segment_match = _match_nonwildcard_segment(expected, request[index]) if index < len(request) else None
        if segment_match is None:
            return None
        parameter_name, segment_precedence = segment_match
        if parameter_name is not None:
            parameters[parameter_name] = request[index]
        precedence.append(segment_precedence)

    if len(template) != len(request):
        return None
    return parameters, tuple(precedence)


def _query_items(query: Any) -> list[tuple[str, str]]:
    multi_items = getattr(query, "multi_items", None)
    if callable(multi_items):
        return [(str(key), str(value)) for key, value in multi_items()]
    if not isinstance(query, Mapping):
        return []
    return [(str(key), str(value)) for key, value in query.items()]


def _match_query_parts(
    template: Sequence[tuple[str, str]], query: Any
) -> tuple[dict[str, str], tuple[int, ...], frozenset[str]] | None:
    values: dict[str, list[str]] = {}
    for key, value in _query_items(query):
        values.setdefault(key.casefold(), []).append(value)

    parameters: dict[str, str] = {}
    precedence: list[int] = []
    matched_names: set[str] = set()
    for name, expected in template:
        actual_values = values.get(name.casefold(), [])
        if not actual_values:
            return None
        matched_names.add(name)
        parameter = _template_parameter(expected)
        actual = actual_values[0]
        if parameter:
            parameters[parameter[0]] = actual
            precedence.append(2)
        elif actual != expected:
            return None
        else:
            precedence.append(3)
    return parameters, tuple(precedence), frozenset(matched_names)


def _match_operation(api_path: str, url_template: str, path: str, query: Any) -> RouteMatch | None:
    template_path, query_template = _template_parts(url_template)
    template_segments = _path_segments(api_path) + _path_segments(template_path)
    path_match = _match_segments(template_segments, _path_segments(path))
    if path_match is None:
        return None
    query_match = _match_query_parts(query_template, query)
    if query_match is None:
        return None
    path_parameters, path_precedence = path_match
    query_parameters, query_precedence, matched_query_parameters = query_match
    path_parameters.update(query_parameters)
    precedence = (
        len(template_segments),
        *path_precedence,
        len(query_template),
        *query_precedence,
    )
    return RouteMatch(
        parameters=path_parameters,
        precedence=precedence,
        query_parameters=matched_query_parameters,
    )


def _match_path_prefix(prefix: str, path: str) -> RouteMatch | None:
    prefix_segments = _path_segments(prefix)
    request_segments = _path_segments(path)
    if len(request_segments) < len(prefix_segments):
        return None
    if any(
        expected.casefold() != actual.casefold()
        for expected, actual in zip(prefix_segments, request_segments, strict=False)
    ):
        return None
    return RouteMatch(
        parameters={},
        precedence=(len(prefix_segments), *([3] * len(prefix_segments)), 0),
    )


@lru_cache(maxsize=1024)
def _matches_api_path(prefix: str, path: str) -> bool:
    return _match_path_prefix(prefix, path) is not None


def _remove_path_prefix(path: str, prefix: str) -> str:
    normalized_prefix = _normalize_path(prefix)
    incoming = path or "/"
    if normalized_prefix == "/":
        return incoming
    lowered_path = incoming.casefold()
    lowered_prefix = normalized_prefix.casefold()
    if lowered_path == lowered_prefix:
        return ""
    if lowered_path.startswith(lowered_prefix + "/"):
        return incoming[len(normalized_prefix) :]
    return incoming


# The gateway's route index (app/proxy.py) is derived from these fields alone.
# Assigning one bumps the generation so a stale index is rebuilt; writes to any
# other field leave it valid, because everything else is read live per request.
_ROUTE_INDEX_FIELDS = frozenset({"api_version_set", "api_version", "api_path_prefix", "path_prefix", "url_template"})
_route_index_generation = 0


def route_index_generation() -> int:
    return _route_index_generation


class RouteConfig(_FastDeepCopyModel):
    name: str
    path_prefix: str
    host_match: list[str] = Field(default_factory=list)
    methods: list[str] | None = None
    api_id: str | None = None
    operation_id: str | None = None
    upstream_base_url: str
    upstream_path_prefix: str = ""
    backend: str | None = None
    product: str | None = None
    products: list[str] = Field(default_factory=list)
    api_version_set: str | None = None
    api_version: str | None = None
    api_protocols: list[str] | None = Field(default=None, exclude=True, repr=False)
    subscription_header_names: list[str] | None = None
    subscription_query_param_names: list[str] | None = None
    # Whether `Authorization: Bearer <key>` is read as a subscription key.
    subscription_key_bearer: bool = Field(default=False, exclude_if=lambda value: not value)
    # The owning API's subscriptionRequired; None keeps the gateway-wide setting.
    subscription_required: bool | None = Field(default=None, exclude_if=lambda value: value is None)
    authz: RouteAuthzConfig | None = None
    policies_xml: str | None = None
    policies_xml_documents: list[str] = Field(default_factory=list)
    url_template: str | None = Field(default=None, exclude=True, repr=False)
    api_path_prefix: str | None = Field(default=None, exclude=True, repr=False)
    api_upstream_path_prefix: str | None = Field(default=None, exclude=True, repr=False)
    upstream_path_uses_operation_prefix: bool = Field(default=False, exclude=True, repr=False)

    def __setattr__(self, name: str, value: Any) -> None:
        if name in _ROUTE_INDEX_FIELDS:
            global _route_index_generation
            _route_index_generation += 1
        super().__setattr__(name, value)

    def matches(self, *, method: str, path: str, query: Any = None) -> bool:
        return self.match(method=method, path=path, query=query) is not None

    def match(self, *, method: str, path: str, query: Any = None) -> RouteMatch | None:
        if self.url_template is not None:
            path_match = _match_operation(self.api_path_prefix or self.path_prefix, self.url_template, path, query)
        else:
            path_match = _match_path_prefix(self.path_prefix, path)
        if path_match is None:
            return None
        if self.methods and method.upper() not in {item.upper() for item in self.methods}:
            return None
        # APIM's public docs describe template forms but not tie-breaking. This
        # score follows observed APIM precedence: literals, then parameters,
        # then wildcards; declaration order is used only for exact ties.
        method_precedence = 1 if self.methods else 0
        return RouteMatch(
            path_match.parameters,
            (*path_match.precedence, method_precedence),
            path_match.query_parameters,
        )

    def matches_path(self, path: str, query: Any = None) -> bool:
        return self._path_match(path, query=query) is not None

    def matches_api_path(self, path: str) -> bool:
        prefix = self.api_path_prefix or self.path_prefix
        return _matches_api_path(prefix, path)

    def _path_match(self, path: str, *, query: Any = None) -> RouteMatch | None:
        if self.url_template is not None:
            return _match_operation(self.api_path_prefix or self.path_prefix, self.url_template, path, query)
        return _match_path_prefix(self.path_prefix, path)

    def build_upstream_url(self, path: str, *, upstream_base_url: str | None = None) -> str:
        return self._build_upstream_url(path, upstream_base_url=upstream_base_url)

    def build_rewritten_upstream_url(self, path: str, *, upstream_base_url: str | None = None) -> str:
        """Build a rewrite-uri target relative to the backend service URL.

        The rewrite-uri template is relative to the backend service path; it
        does not inherit the route's public or operation path prefixes.
        https://learn.microsoft.com/en-us/azure/api-management/rewrite-uri-policy
        """
        base = (upstream_base_url or self.upstream_base_url).rstrip("/")
        target_path = path if path.startswith("/") else f"/{path}"
        return base + target_path

    def _build_upstream_url(self, path: str, *, upstream_base_url: str | None = None) -> str:
        source_prefix = self.path_prefix
        if self.url_template is not None and not self.upstream_path_uses_operation_prefix:
            source_prefix = self.api_path_prefix or self.path_prefix
        remainder = _remove_path_prefix(path, source_prefix)
        if remainder and not remainder.startswith("/"):
            remainder = "/" + remainder
        upstream_prefix_value = self.upstream_path_prefix
        if self.url_template is not None and not self.upstream_path_uses_operation_prefix:
            if self.api_upstream_path_prefix is not None:
                upstream_prefix_value = self.api_upstream_path_prefix
        upstream_prefix = upstream_prefix_value.rstrip("/")
        upstream_path = (upstream_prefix + remainder) if upstream_prefix else remainder
        if not upstream_path:
            upstream_path = "/"
        base = (upstream_base_url or self.upstream_base_url).rstrip("/")
        return base + upstream_path


MANAGED_GATEWAY_ID = "managed"


class GatewayLocationConfig(_FastDeepCopyModel):
    name: str


class GatewayResourceConfig(_FastDeepCopyModel):
    """A managed or self-hosted gateway resource.

    ``access_token`` is accepted from authored configuration but is never
    exposed by the configuration snapshot.  Azure issues this credential from
    the control plane; the simulator models the same boundary as a configured
    per-gateway secret with an optional expiry.
    """

    model_config = ConfigDict(extra="forbid")

    location: GatewayLocationConfig | None = None
    description: str | None = None
    access_token: SecretStr | None = Field(default=None, repr=False)
    access_token_expires_at: str | None = None


class WorkspaceGatewayConfig(_FastDeepCopyModel):
    """A dedicated workspace gateway, told apart from the managed gateway by Host.

    Azure gives each workspace gateway its own hostname
    (``<gateway-name>-<hash>.gateway.<region>.azure-api.net``). Locally a
    request arrives on this gateway when its Host matches one of ``host_names``;
    with none listed, ``<gateway-id>.gateway.localhost`` is used, which resolves
    to the loopback address without any DNS setup.
    https://learn.microsoft.com/en-us/azure/api-management/workspaces-overview
    """

    model_config = ConfigDict(extra="forbid")

    display_name: str | None = None
    description: str | None = None
    host_names: list[str] = Field(default_factory=list)

    def effective_host_names(self, gateway_id: str) -> list[str]:
        return list(self.host_names) or [f"{gateway_id}.gateway.localhost"]


class WorkspaceConfig(_FastDeepCopyModel):
    """A team-owned slice of the service, as in APIM Premium and v2 workspaces.

    Resources join a workspace through their own ``workspace`` field. Policy
    fragments are plain XML strings, so the workspace lists the fragment IDs it
    owns instead. ``gateways`` names the gateways that serve the workspace's
    APIs: workspace gateway IDs, and ``managed`` for the default gateway (the v2
    tiers' ``serveOn: workspaceAndDefault``).
    """

    model_config = ConfigDict(extra="forbid")

    display_name: str | None = None
    description: str | None = None
    gateways: list[str] = Field(default_factory=lambda: [MANAGED_GATEWAY_ID])
    policies_xml: str | None = None
    policy_fragments: list[str] = Field(default_factory=list)


class GatewayConfig(_FastDeepCopyModel):
    schema_version: int = 1
    service: ServiceMetadataConfig = Field(default_factory=ServiceMetadataConfig)
    allowed_origins: list[str] = Field(default_factory=lambda: [http_url("localhost:8000")])
    allow_anonymous: bool = False
    client_certificate: ClientCertificateConfig = Field(default_factory=ClientCertificateConfig)
    network_security: NetworkSecurityConfig = Field(default_factory=NetworkSecurityConfig)
    certificates: dict[str, TLSCertificateConfig] = Field(default_factory=dict)
    allow_simulated_certificate_authentication: bool = False
    workload_identity: WorkloadIdentityConfig = Field(default_factory=WorkloadIdentityConfig)
    oidc: OIDCConfig | None = None
    oidc_providers: dict[str, OIDCConfig] = Field(default_factory=dict)
    # validate-azure-ad-token discovers keys at {entra_authority}/{tenant-id}/v2.0.
    # Point it at a local OIDC provider to validate locally issued tokens.
    entra_authority: str = "https://login.microsoftonline.com"
    global_schemas: dict[str, GlobalSchemaConfig] = Field(default_factory=dict)
    products: dict[str, ProductConfig] = Field(default_factory=dict)
    named_values: dict[str, NamedValueConfig] = Field(default_factory=dict)
    loggers: dict[str, LoggerConfig] = Field(default_factory=dict)
    diagnostics: dict[str, DiagnosticConfig] = Field(default_factory=dict)
    users: dict[str, UserConfig] = Field(default_factory=dict)
    groups: dict[str, GroupConfig] = Field(default_factory=dict)
    tags: dict[str, TagConfig] = Field(default_factory=dict)
    subscription: SubscriptionConfig = Field(default_factory=SubscriptionConfig)
    secret_storage: SecretStorageConfig = Field(default_factory=SecretStorageConfig)
    control_plane: ControlPlaneConfig = Field(default_factory=ControlPlaneConfig)
    portal: PortalConfig = Field(default_factory=PortalConfig)
    portal_content: PortalContentConfig = Field(default_factory=PortalContentConfig)
    api_center: ApiCenterState = Field(default_factory=ApiCenterState)
    monitoring: MonitoringConfig = Field(default_factory=MonitoringConfig)
    notification_recipients: dict[str, NotificationRecipientConfig] = Field(default_factory=dict)
    email_templates: dict[str, EmailTemplateConfig] = Field(default_factory=dict)
    email_settings: EmailSettingsConfig = Field(default_factory=EmailSettingsConfig)
    security_governance: SecurityGovernanceConfig = Field(default_factory=SecurityGovernanceConfig)
    security_observability: SecurityObservabilityConfig = Field(default_factory=SecurityObservabilityConfig)
    security_ingress: SecurityIngressConfig = Field(default_factory=SecurityIngressConfig)
    throttling: RateLimitSettings = Field(default_factory=RateLimitSettings)
    local_messaging: LocalMessagingConfig = Field(default_factory=LocalMessagingConfig)
    proxy_timeout_seconds: float = 30.0
    proxy_max_attempts: int = 1
    proxy_retry_statuses: list[int] = Field(default_factory=lambda: [502, 503, 504])
    proxy_streaming: bool = True
    # How llm-* policies count prompt and completion text: cl100k_base as Azure does, or the
    # length-based `estimate` (about four characters per token). See app/llm_tokens.py.
    llm_tokenizer: LlmTokenizer = "cl100k_base"
    # These headers describe the simulator, not Azure API Management. They are
    # compatibility switches for demos that explicitly depend on them.
    inject_simulator_identity_headers: bool = False
    emit_simulator_response_headers: bool = False
    propagate_simulator_correlation_id: bool = False
    max_request_body_bytes: int = 1_048_576
    cache_enabled: bool = False
    cache_ttl_seconds: float = 5.0
    cache_max_entries: int = 1024
    trace_enabled: bool = False
    trace_allow_unauthenticated: bool = False
    api_version_sets: dict[str, ApiVersionSetConfig] = Field(default_factory=dict)
    policy_fragments: dict[str, str] = Field(default_factory=dict)
    policies_xml: str | None = None
    policies_xml_documents: list[str] = Field(default_factory=list)
    backends: dict[str, BackendConfig] = Field(default_factory=dict)
    apis: dict[str, ApiConfig] = Field(default_factory=dict)
    routes: list[RouteConfig] = Field(default_factory=list)
    gateways: dict[str, GatewayResourceConfig] = Field(default_factory=dict, exclude_if=lambda value: not value)
    workspaces: dict[str, WorkspaceConfig] = Field(default_factory=dict, exclude_if=lambda value: not value, repr=False)
    workspace_gateways: dict[str, WorkspaceGatewayConfig] = Field(
        default_factory=dict, exclude_if=lambda value: not value, repr=False
    )

    def __deepcopy__(self, memo: dict[int, Any] | None = None) -> Self:
        with collection_paused():
            return super().__deepcopy__(memo)

    def materialize_routes(self) -> list[RouteConfig]:
        """Flatten the API catalogue into the flat route table the gateway matches.

        An API with operations becomes one route per operation, each inheriting
        from the API whatever it does not state for itself. An API with no
        operations has no gateway route.
        """
        if not self.apis:
            return list(self.routes)

        out: list[RouteConfig] = []
        for api_id, api in self.apis.items():
            api_base = ("/" + (api.path or "").strip("/")).rstrip("/") or "/"
            api_policy_docs = [api.policies_xml] if api.policies_xml else []

            if not api.operations:
                continue

            out.extend(
                _operation_route(api_id, api, operation_id, op, api_base, api_policy_docs)
                for operation_id, op in api.operations.items()
            )
        return out


def _api_policy_xml_entries(api_id: str, api: ApiConfig) -> list[tuple[str, str]]:
    """Policy XML values authored by one API and its operations."""
    entries: list[tuple[str, str]] = []
    if api.policies_xml:
        entries.append((f"API {api_id}", api.policies_xml))
    for operation_id, operation in api.operations.items():
        if operation.policies_xml:
            entries.append((f"operation {api_id}:{operation_id}", operation.policies_xml))
    return entries


def _route_policy_xml_entries(route: RouteConfig) -> list[tuple[str, str]]:
    """Policy XML values authored by one legacy route."""
    entries: list[tuple[str, str]] = []
    for index, xml in enumerate(route.policies_xml_documents):
        if xml:
            entries.append((f"route {route.name} document {index}", xml))
    if route.policies_xml:
        entries.append((f"route {route.name}", route.policies_xml))
    return entries


def _scope_policy_xml_entries(cfg: GatewayConfig) -> list[tuple[str, str]]:
    """Policy XML values authored at workspace and product scope."""
    workspaces = [(f"workspace {key}", item.policies_xml) for key, item in cfg.workspaces.items() if item.policies_xml]
    products = [(f"product {key}", item.policies_xml) for key, item in cfg.products.items() if item.policies_xml]
    return [*workspaces, *products]


def _policy_xml_entries(cfg: GatewayConfig) -> list[tuple[str, str]]:
    """Policy XML values authored in the gateway document and its scopes."""
    entries: list[tuple[str, str]] = []
    for index, xml in enumerate(cfg.policies_xml_documents):
        if xml:
            entries.append((f"gateway document {index}", xml))
    if cfg.policies_xml:
        entries.append(("gateway", cfg.policies_xml))
    entries.extend(_scope_policy_xml_entries(cfg))
    for api_id, api in cfg.apis.items():
        entries.extend(_api_policy_xml_entries(api_id, api))
    for route in cfg.routes:
        entries.extend(_route_policy_xml_entries(route))
    return entries


def _validate_graphql_configs(cfg: GatewayConfig) -> None:
    from app.graphql_resolvers import validate_graphql_api

    for api_id, api in cfg.apis.items():
        if api.graphql is not None:
            try:
                validate_graphql_api(api.graphql, cfg)
            except ValueError as exc:
                raise ValueError(f"Invalid GraphQL API at {api_id}: {exc}") from exc


# Policy texts whose syntax check passed. The check is a pure function of the text, and a materialised
# route repeats its API's and operation's text, so a configuration of n operations holds about n copies
# of each document. Only a pass is kept: a failing text is checked again, and raises again, every time.
# After a configuration passes, the set is cut back to that configuration's texts, so an edited document's
# earlier texts are not kept; within one validation it is emptied when it reaches its cap.
_SYNTAX_VALID: set[str] = set()
_SYNTAX_VALID_CAP = 32768


def _check_policy_syntax(xml: str) -> None:
    """validate_policy_xml_syntax, skipping a text that has already passed."""
    from app.effective_policy import validate_policy_xml_syntax

    if xml in _SYNTAX_VALID:
        return
    root = validate_policy_xml_syntax(xml)
    if root is not None:
        # The reference scan that follows reads the same tree: one parse of the text serves both.
        from app.config_references import note_parsed_policy

        note_parsed_policy(xml, root)
    if len(_SYNTAX_VALID) >= _SYNTAX_VALID_CAP:
        _SYNTAX_VALID.clear()
    _SYNTAX_VALID.add(xml)


def validate_policy_config(cfg: GatewayConfig) -> GatewayConfig:
    """Reject malformed policy documents before the gateway can serve them."""
    from app.config_references import forget_references_except, validate_references
    from app.policy_fragments import validate_config_fragments

    validate_config_fragments(cfg)
    texts: set[str] = set()
    for location, xml in _policy_xml_entries(cfg):
        try:
            _check_policy_syntax(xml)
        except ValueError as exc:
            raise ValueError(f"Invalid policy XML at {location}: {exc}") from exc
        texts.add(xml)
    _validate_graphql_configs(cfg)
    validate_references(cfg)

    from app.workspaces import validate_workspace_isolation

    validate_workspace_isolation(cfg)
    # Both caches are keyed by policy text. Keeping only this configuration's texts bounds them by the
    # configuration's own size, however many edits a long-running process has seen.
    _SYNTAX_VALID.intersection_update(texts)
    forget_references_except(texts.union(cfg.policy_fragments.values()))
    return cfg


def _url_template_prefix(url_template: str) -> str:
    """The fixed leading path of an operation template."""
    path, _ = _template_parts(url_template)
    marker_positions = [position for position in (path.find("{"), path.find("*")) if position >= 0]
    if marker_positions:
        path = path[: min(marker_positions)]
    return path.rstrip("/")


def _operation_upstream_prefix(api: Any, op: Any, op_prefix: str) -> str:
    """Where the operation lands upstream.

    An operation that states its own prefix wins outright. Otherwise it keeps
    the legacy materialized prefix for projections; matching uses the API path
    and the request remainder to compose the actual upstream URL.
    """
    if op.upstream_path_prefix is not None:
        return op.upstream_path_prefix
    api_prefix = api.upstream_path_prefix.rstrip("/")
    if not op_prefix or op_prefix == "/":
        return api_prefix
    return f"{api_prefix}{op_prefix}" if api_prefix else op_prefix


def _operation_route(
    api_id: str, api: Any, operation_id: str, op: Any, api_base: str, api_policy_docs: list[str]
) -> RouteConfig:
    """One route for one operation, inheriting anything it does not state itself."""
    op_prefix = _url_template_prefix(op.url_template)
    full_prefix = api_base.rstrip("/")
    if op_prefix and op_prefix != "/":
        full_prefix += op_prefix
    full_prefix = full_prefix or "/"

    policies = [*api_policy_docs, op.policies_xml] if op.policies_xml else list(api_policy_docs)
    op_products = op.products if op.products is not None else api.products

    return RouteConfig(
        name=f"{api.name}:{op.name}",
        path_prefix=full_prefix,
        methods=[op.method],
        api_id=api_id,
        operation_id=operation_id,
        upstream_base_url=op.upstream_base_url or api.upstream_base_url,
        upstream_path_prefix=_operation_upstream_prefix(api, op, op_prefix),
        url_template=op.url_template,
        api_path_prefix=api_base,
        api_upstream_path_prefix=api.upstream_path_prefix,
        upstream_path_uses_operation_prefix=op.upstream_path_prefix is not None,
        api_protocols=list(api.protocols),
        backend=op.backend or api.backend,
        products=list(op_products or []),
        api_version_set=op.api_version_set or api.api_version_set,
        api_version=op.api_version or api.api_version,
        subscription_header_names=op.subscription_header_names or api.subscription_header_names,
        subscription_query_param_names=op.subscription_query_param_names or api.subscription_query_param_names,
        subscription_key_bearer=api.subscription_key_bearer == "enabled",
        subscription_required=api.subscription_required,
        authz=op.authz,
        policies_xml_documents=policies,
    )


class OperationConfig(_FastDeepCopyModel):
    name: str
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
    tags: list[str] = Field(default_factory=list)
    template_parameters: list[OperationParameterConfig] = Field(default_factory=list)
    request: OperationRequestMetadataConfig | None = None
    responses: list[OperationResponseMetadataConfig] = Field(default_factory=list)


class ApiConfig(_FastDeepCopyModel):
    name: str
    path: str
    upstream_base_url: str
    upstream_path_prefix: str = ""
    backend: str | None = None
    # Learn documents the protocols property but not the omitted-field default;
    # preserve legacy simulator configs by exposing both schemes until set.
    protocols: list[str] = Field(default_factory=lambda: ["http", "https"])
    translate_required_query_parameters: Literal["template", "query"] = "template"
    products: list[str] = Field(default_factory=list)
    api_version_set: str | None = None
    api_version: str | None = None
    revision: str | None = None
    revision_description: str | None = None
    version_description: str | None = None
    source_api_id: str | None = None
    is_current: bool | None = None
    is_online: bool | None = None
    # APIM's subscriptionRequired. True demands a key valid for this API (API-,
    # product-, all-APIs- or service-scoped); False serves calls with or without
    # a key whatever its products require. Left out, it is true: Azure stores
    # true for an API created without it (observed on a live APIM, 2026-12-05).
    subscription_required: bool = True
    subscription_header_names: list[str] | None = None
    subscription_query_param_names: list[str] | None = None
    # APIM's subscriptionKeyParameterNames.bearer. "enabled" also accepts the key
    # as `Authorization: Bearer <key>`, after the header and the query parameter.
    # Left out, it is disabled, as on Azure.
    subscription_key_bearer: Literal["enabled", "disabled"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    policies_xml: str | None = None
    tags: list[str] = Field(default_factory=list)
    operations: dict[str, OperationConfig] = Field(default_factory=dict)
    schemas: dict[str, ApiSchemaConfig] = Field(default_factory=dict)
    revisions: dict[str, ApiRevisionConfig] = Field(default_factory=dict)
    releases: dict[str, ApiReleaseConfig] = Field(default_factory=dict)
    graphql: GraphQLApiConfig | None = None
    # None means unassigned: a service-level API is on the managed gateway and a
    # workspace API follows its workspace's gateways.
    gateways: list[str] | None = Field(default=None, exclude_if=lambda value: value is None)
    workspace: str | None = Field(default=None, exclude_if=lambda value: value is None, repr=False)


def _default_config_from_env() -> GatewayConfig:
    backend_base_url = os.getenv("BACKEND_BASE_URL", http_url("mock-backend:8080"))
    backend_path_prefix = os.getenv("BACKEND_PATH_PREFIX", "/api")
    oidc_issuer = os.getenv("OIDC_ISSUER", "").strip()
    oidc_audience = os.getenv("OIDC_AUDIENCE", "").strip()
    oidc_jwks_uri = os.getenv("OIDC_JWKS_URI", "").strip()
    default_allowed_origins = ",".join([http_url("localhost:3000"), http_url("localhost:8000")])
    allowed_origins = [
        origin.strip() for origin in os.getenv("ALLOWED_ORIGINS", default_allowed_origins).split(",") if origin.strip()
    ]
    allow_anonymous = os.getenv("ALLOW_ANONYMOUS", "true").lower() == "true"
    oidc_values = {
        "OIDC_ISSUER": oidc_issuer,
        "OIDC_AUDIENCE": oidc_audience,
        "OIDC_JWKS_URI": oidc_jwks_uri,
    }
    missing_oidc = [name for name, value in oidc_values.items() if not value]
    if len(missing_oidc) != len(oidc_values) and missing_oidc:
        raise ValueError(f"incomplete OIDC configuration; missing {', '.join(missing_oidc)}")
    if not allow_anonymous and missing_oidc:
        raise ValueError("OIDC_ISSUER, OIDC_AUDIENCE, and OIDC_JWKS_URI are required when ALLOW_ANONYMOUS=false")
    oidc_config = (
        OIDCConfig(issuer=oidc_issuer, audience=oidc_audience, jwks_uri=oidc_jwks_uri) if not missing_oidc else None
    )

    subscription_key = os.getenv("APIM_SUBSCRIPTION_KEY", "")
    keys: dict[str, SubscriptionIdentity] = {}
    subscriptions: dict[str, Subscription] = {}
    if subscription_key:
        default_subscription = Subscription(
            id="sub-default",
            name="default",
            keys=SubscriptionKeyPair(
                primary=subscription_key,
                secondary=f"{subscription_key}-secondary",
            ),
            products=["default"],
        )
        subscriptions[default_subscription.id] = default_subscription
        keys[subscription_key] = default_subscription.identity()

    client_id = os.getenv("APIM_CLIENT_ID", "").strip()
    client_secret = os.getenv("APIM_CLIENT_SECRET", "").strip()
    control_plane = ControlPlaneConfig()
    if client_id and client_secret:
        client = LocalClientConfig(secret=client_secret, roles=["contributor"])
        control_plane = ControlPlaneConfig(enabled=True, local_clients={client_id: client})

    return GatewayConfig(
        allowed_origins=allowed_origins or ["*"],
        allow_anonymous=allow_anonymous,
        oidc=oidc_config,
        products={"default": ProductConfig(name="Default", require_subscription=bool(subscription_key))},
        subscription=SubscriptionConfig(required=bool(subscription_key), keys=keys, subscriptions=subscriptions),
        control_plane=control_plane,
        routes=[
            RouteConfig(
                name="default",
                path_prefix="/api",
                upstream_base_url=backend_base_url,
                upstream_path_prefix=backend_path_prefix,
                product="default",
            )
        ],
    )


class ConfigFileError(ValueError):
    """The configuration file could not be used; the message names the file and what to change."""


def _config_file_problem(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        lines = [
            f"  {'.'.join(str(part) for part in error['loc']) or '(top level)'}: {error['msg']}"
            for error in exc.errors(include_url=False)
        ]
        return "\n".join([f"{len(lines)} setting(s) are not valid:", *lines])
    if isinstance(exc, json.JSONDecodeError):
        return f"not valid JSON at line {exc.lineno}, column {exc.colno}: {exc.msg}"
    if isinstance(exc, OSError):
        return f"cannot read the file: {exc.strerror or exc}"
    return str(exc)


def load_config() -> GatewayConfig:
    config_path = os.getenv("APIM_CONFIG_PATH", "").strip()
    if not config_path:
        return _default_config_from_env()
    try:
        return _load_config_file(config_path)
    except (OSError, ValueError) as exc:  # JSONDecodeError and ValidationError are ValueErrors
        raise ConfigFileError(f"Cannot load {config_path}: {_config_file_problem(exc)}") from exc


def _load_config_file(config_path: str) -> GatewayConfig:
    with open(config_path, encoding="utf-8") as f:
        data = json.load(f)
    decoded = decrypt_config(data)
    if decoded.get("secret_storage", {}).get("enabled") and data.get("format") != "apim-encrypted-config-v1":
        raise ValueError("Encrypted secret storage requires an encrypted configuration file")
    region = os.getenv("APIM_REGION", "").strip()
    if region:
        decoded.setdefault("service", {})["region"] = region
    directory = decoded.pop("policy_fragments_directory", None)
    if directory:
        decoded["policy_fragments"] = merge_policy_fragment_files(
            decoded.get("policy_fragments") or {}, Path(config_path).parent / directory
        )
    return validate_policy_config(GatewayConfig.model_validate(decoded))


def read_policy_fragment_files(directory: Path) -> dict[str, str]:
    """Read fragments kept as files: ``<id>.xml`` or the APIOps ``<id>/policy.xml`` layout.

    The fragment ID is the file stem or the APIOps folder name, matching the
    ``fragment-id`` an ``include-fragment`` element uses.
    """
    if not directory.is_dir():
        raise ValueError(f"Policy fragments directory not found: {directory}")
    fragments: dict[str, str] = {}
    candidates = [(path.stem, path) for path in directory.glob("*.xml")]
    candidates += [(path.parent.name, path) for path in directory.glob("*/policy.xml")]
    for fragment_id, path in sorted(candidates):
        if fragment_id in fragments:
            raise ValueError(f"Policy fragment {fragment_id} is defined by more than one file in {directory}")
        fragments[fragment_id] = path.read_text(encoding="utf-8").strip()
    return fragments


def merge_policy_fragment_files(inline: dict[str, str], directory: Path) -> dict[str, str]:
    from_files = read_policy_fragment_files(directory)
    duplicated = sorted(set(inline) & set(from_files))
    if duplicated:
        raise ValueError(f"Policy fragments defined both inline and as files: {', '.join(duplicated)}")
    return {**inline, **from_files}
