"""Run the policies in a document, section by section.

This is also the import path for everything in the policy modules: the names
below that this module does not use are here so `from app.policy import X`
keeps working. To patch one in a test, patch it in the module that uses it.
"""

# ruff: noqa: F401 - re-exports, see above

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import ipaddress
import json
import math
import random
import re
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Iterator, Mapping, MutableMapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, overload
from urllib.parse import parse_qsl, urlsplit
from xml.etree.ElementTree import Element

import httpx
import jwt
from defusedxml import ElementTree
from fastapi import HTTPException
from jsonschema import Draft4Validator, FormatChecker, SchemaError
from jwt.algorithms import ECAlgorithm, HMACAlgorithm, RSAAlgorithm
from jwt.exceptions import (
    ExpiredSignatureError,
    ImmatureSignatureError,
    InvalidSignatureError,
    InvalidTokenError,
    MissingRequiredClaimError,
)

from app import trace_entries
from app.apim_expr import (
    CalloutResponse,
    JwtValue,
    build_expression_context,
    evaluate_apim_condition,
    evaluate_apim_expression,
    is_apim_expression,
)
from app.config import GatewayConfig
from app.gateway_errors import gateway_error_body
from app.named_values import (
    mask_secret_data,
    resolve_named_values_in_text,
    validate_named_value_references,
)
from app.policy_access import (
    _CORS_DEFAULT_PORTS,
    _IP_FILTER_REFUSAL,
    CheckHeader,
    Cors,
    IpAddress,
    IpFilter,
    _cors_origin_key,
    _cors_values,
    _parse_check_header,
    _parse_cors,
    _parse_ip_address,
    _parse_ip_filter,
    _parse_ip_range,
)
from app.policy_authentication import (
    AuthenticationBasic,
    AuthenticationCertificate,
    AuthenticationManagedIdentity,
    _parse_authentication_basic,
    _parse_authentication_certificate,
    _parse_authentication_managed_identity,
    issue_local_managed_identity_token,
)
from app.policy_cache import (
    CacheLookup,
    CacheLookupValue,
    CacheRemoveValue,
    CacheStore,
    CacheStoreValue,
    ResponseCacheEntry,
    ResponseCachePolicyContext,
    ValueCacheEntry,
    _apply_downstream_cache_headers,
    _build_response_cache_key,
    _cleanup_value_cache,
    _normalize_cache_caching_type,
    _normalize_downstream_caching_type,
    _parse_cache_lookup,
    _parse_cache_lookup_value,
    _parse_cache_remove_value,
    _parse_cache_store,
    _parse_cache_store_value,
    _validate_cache_enum,
    _vary_values,
)
from app.policy_catalogue import CATALOGUE, policy_element
from app.policy_errors import PolicyConnectionError, element_name
from app.policy_expr_types import element_type_error
from app.policy_jwt import (
    _DEFAULT_JWT_FAILURE_MESSAGES,
    _JWT_TOKEN_TYPE,
    _SUPPORTED_JWT_ALGORITHMS,
    ENTRA_AUTHORITY,
    IssuerSigningKey,
    RequiredClaim,
    ValidateAzureAdToken,
    ValidateJwt,
    _application_ids,
    _decode_policy_key,
    _decode_signed_token,
    _decode_unsigned_token,
    _dotnet_time,
    _expired_token_error,
    _invalid_issuer_error,
    _jwk_to_key,
    _JwtValidationError,
    _key_not_found_error,
    _load_openid_configuration,
    _parse_issuer_signing_keys,
    _parse_required_claims,
    _parse_validate_azure_ad_token,
    _parse_validate_jwt,
    _token_error,
    _unverified_claims,
)
from app.policy_llm import (
    _DEFAULT_DIMENSION_SOURCES,
    LLM_QUOTA_PERIODS,
    LLM_RATE_WINDOW_SECONDS,
    EmitMetric,
    LlmEmitTokenMetric,
    LlmEmitTokenMetricDeferred,
    LlmTokenLimit,
    LlmTokenLimitDeferred,
    _default_llm_dimension_value,
    _estimate_llm_tokens_from_text,
    _llm_consumed_tokens,
    _llm_message_part_text,
    _llm_message_texts,
    _llm_observed_usage,
    _llm_prompt_text,
    _llm_quota_entry,
    _llm_quota_window,
    _llm_rate_bucket,
    _llm_rate_retry_after,
    _llm_rate_tokens_used,
    _llm_request_is_streaming,
    _llm_top_level_prompt_texts,
    _llm_usage_counts,
    _llm_usage_from_response,
    _llm_usage_from_sse,
    _looks_like_sse,
    _parse_emit_metric,
    _parse_llm_emit_token_metric,
    _parse_llm_token_limit,
    _prune_llm_rate_bucket,
    _sse_delta_texts,
    _sse_json_payloads,
)
from app.policy_model import (
    Always,
    BooleanConstant,
    Condition,
    DeferredPolicyAction,
    ExpressionCondition,
    HeaderEquals,
    HeaderStartsWith,
    MethodIs,
    MultiValueMap,
    NoOp,
    PathStartsWith,
    PolicyDocument,
    PolicyNode,
    PolicyRequest,
    PolicyRuntime,
    PolicyTraceCollector,
    QueryEquals,
    ResponseSpec,
    _annotate_policy_node,
    parse_condition,
)
from app.policy_rawxml import parse_policy_xml
from app.policy_response import (
    MockResponse,
    ReturnResponse,
    _encode_mock_response_example,
    _mock_operation,
    _mock_representation,
    _mock_response_sample,
    _mock_schema_sample,
    _parse_mock_response,
    _parse_return_response,
    _ReturnResponseStatus,
)
from app.policy_rewrite import (
    _IMMUTABLE_HEADERS,
    _REWRITE_URI_PARAMETER,
    _SET_HEADER_ACTIONS,
    RewriteUri,
    SetBody,
    SetHeader,
    SetQueryParameter,
    SetVariable,
    _parse_exists_action,
    _parse_rewrite_uri,
    _parse_set_body,
    _parse_set_header,
    _parse_set_query_parameter,
    _parse_set_variable,
    _protected_header_action,
    _render_exists_action,
    _rewrite_uri_copies_unmatched,
    _rewrite_uri_target,
    _sync_expression_header,
)
from app.policy_schema import (
    _JSON_DECODER,
    SchemaViolation,
    _api_content_schema,
    _content_schema,
    _declared_response,
    _first_schema_error,
    _global_schema_resolution,
    _json_array_item,
    _json_line_position,
    _json_object_member,
    _json_pointer,
    _json_schema_document,
    _json_value_index,
    _normalise_json_schema,
    _normalise_json_value,
    _normalise_schema_object,
    _operation_representation,
    _operation_request_metadata,
    _resolve_schema_node,
    _schema_composite_sample,
    _schema_definition,
    _schema_map,
    _schema_node_from_document,
    _schema_sample,
    _schema_scalar_sample,
    _schema_structured_sample,
    _SchemaResolution,
    _skip_json_whitespace,
    _validation_message,
)
from app.policy_throttling import (
    Quota,
    QuotaByKey,
    QuotaByKeyDeferred,
    QuotaDeferred,
    RateLimit,
    RateLimitByKey,
    RateLimitByKeyDeferred,
    ThrottleRule,
    _claim_quota_key_increment,
    _configured_rate_limit_bucket,
    _parse_quota,
    _parse_quota_by_key,
    _parse_rate_limit,
    _parse_rate_limit_by_key,
    _prune_rate_limit_bucket,
    _publish_rate_counts,
    _queue_quota_finalization,
    _quota_bandwidth_exceeded,
    _quota_bandwidth_kilobytes,
    _quota_limit_exceeded,
    _quota_nested_rules,
    _quota_response,
    _quota_window_state,
    _rate_limit_bucket,
    _rate_limit_key,
    _rate_limit_nested_rules,
    _rate_limit_response,
    _rate_limit_retry_after,
    _rate_period,
    _static_period,
    _static_positive_int,
    _subscription_throttle_key,
    _throttle_rule_key,
    _throttle_rule_matches,
    _throttle_target,
    _timespan,
)
from app.policy_validation import (
    _INTERNAL_ERROR_PUBLIC_MESSAGE,
    _VALIDATION_REASONS,
    VALIDATION_ACTIONS,
    ContentTypeMap,
    ValidateContent,
    ValidateContentType,
    ValidateHeaders,
    ValidateParameters,
    ValidateStatusCode,
    _boolean_attribute,
    _coerce_parameter_value,
    _header_as_sent,
    _header_value,
    _parameter_schema,
    _parameter_values,
    _parse_validate_content,
    _parse_validate_headers,
    _parse_validate_parameters,
    _parse_validate_status_code,
    _record_validation_error,
    _single_parameter_value,
    _typed_parameter_enum,
    _validation_action,
)
from app.policy_values import (
    _header_ci,
    _is_deferred_expression,
    _json_error_response,
    _json_throttle_body,
    _nonnegative_policy_int,
    _pending_response_headers,
    _policy_bool,
    _policy_float,
    _policy_int,
    _policy_now,
    _policy_value_or_empty,
    _policy_values,
    _positive_policy_int,
    _queue_response_header,
    _record_entry,
    _record_expression,
    _record_jwt_validation,
    _record_send_request,
    _record_step,
    _record_variable_write,
    _reject_unknown_attributes,
    _request_headers,
    _request_query,
    _required_attr,
    _response_header_target,
    _static_policy_name,
    _stringify_policy_value,
    _text_or_empty,
    _trace_safe_value,
    _validated_policy_int,
    apply_pending_response_headers,
    evaluate_policy_value,
    render_policy_value,
)
from app.throttling_config import TokenBucket, token_bucket
from app.workspaces import backend_visible_to_api


@dataclass(frozen=True)
class Choose(PolicyNode):
    branches: list[tuple[Condition, list[PolicyNode]]]
    otherwise: list[PolicyNode]

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        raise RuntimeError("Choose must be executed through apply_async")

    async def apply_async(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        for cond, steps in self.branches:
            if cond(req):
                _record_step(runtime, "choose", {"branch": "when"})
                return await _apply_steps_async(steps, req, runtime)
        _record_step(runtime, "choose", {"branch": "otherwise"})
        return await _apply_steps_async(self.otherwise, req, runtime)


_RETRY_MAX_COUNT = 50


@dataclass(frozen=True)
class Retry(PolicyNode):
    """Run child policies once, then again while the condition holds.

    https://learn.microsoft.com/en-us/azure/api-management/retry-policy
    The children run before the condition is first evaluated. count (1-50),
    interval, max-interval, delta and first-fast-retry may be expressions.
    Wait times: interval alone is fixed; interval and delta are linear,
    interval + (n - 1) * delta; adding max-interval makes them exponential,
    interval + 2^(n - 1) * random(0.8 delta, 1.2 delta), capped at max-interval.

    A retry that wraps forward-request cannot loop here, because the gateway
    forwards after the backend section. It registers itself for the request
    pipeline, which re-runs its children and forwards again; see
    `request_pipeline._retry_forward_request`.
    """

    condition: Condition
    count: str
    interval: str
    steps: list[PolicyNode]
    max_interval: str | None = None
    delta: str | None = None
    first_fast_retry: str | None = None
    wraps_forward: bool = False

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        raise RuntimeError("Retry must be executed through apply_async")

    def retry_count(self, req: PolicyRequest, runtime: PolicyRuntime | None) -> int:
        raw = render_policy_value(self.count, req, runtime).strip()
        try:
            count = int(raw)
        except ValueError as exc:
            raise HTTPException(status_code=500, detail=f"retry count must be an integer: {raw}") from exc
        if not 1 <= count <= _RETRY_MAX_COUNT:
            raise HTTPException(status_code=500, detail="retry count must be between 1 and 50")
        return count

    def delay_seconds(self, retry_number: int, req: PolicyRequest, runtime: PolicyRuntime | None) -> float:
        """Seconds to wait before retry number `retry_number` (1-based)."""
        if retry_number == 1 and _policy_bool(self.first_fast_retry, req, runtime, default=False):
            return 0.0
        interval = _retry_seconds(self.interval, "interval", req, runtime)
        delta = _retry_seconds(self.delta, "delta", req, runtime) if self.delta else None
        max_interval = _retry_seconds(self.max_interval, "max-interval", req, runtime) if self.max_interval else None
        if delta is None:
            return interval
        if max_interval is None:
            return interval + (retry_number - 1) * delta
        jittered = random.uniform(delta * 0.8, delta * 1.2)  # noqa: S311 - retry jitter, not security
        return min(max_interval, interval + (2 ** (retry_number - 1)) * jittered)

    async def run_children(self, req: PolicyRequest, runtime: PolicyRuntime | None) -> ResponseSpec | None:
        return await _apply_steps_async(self.steps, req, runtime)

    async def apply_async(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        if self.wraps_forward:
            req.variables["_retry_forward"] = self
            _record_step(runtime, "retry", {"attempt": 0, "wraps_forward": True})
            return await self.run_children(req, runtime)
        out = await self.run_children(req, runtime)
        if out is not None:
            return out
        count = self.retry_count(req, runtime)
        for retry_number in range(1, count + 1):
            if not self.condition(req):
                _record_step(runtime, "retry", {"stopped": "condition", "retries": retry_number - 1})
                return None
            delay = self.delay_seconds(retry_number, req, runtime)
            _record_step(runtime, "retry", {"attempt": retry_number, "delay_seconds": delay})
            await retry_sleep(runtime, delay)
            out = await self.run_children(req, runtime)
            if out is not None:
                return out
        _record_step(runtime, "retry", {"stopped": "count", "retries": count})
        return None


def _retry_seconds(value: str | None, name: str, req: PolicyRequest, runtime: PolicyRuntime | None) -> float:
    raw = render_policy_value(value or "", req, runtime).strip()
    try:
        seconds = float(raw)
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=f"retry {name} must be a number of seconds: {raw}") from exc
    if seconds < 0:
        raise HTTPException(status_code=500, detail=f"retry {name} must not be negative")
    return seconds


async def retry_sleep(runtime: PolicyRuntime | None, seconds: float) -> None:
    """Wait between retries; tests replace the sleeper on the runtime."""
    if seconds <= 0:
        return
    sleeper = runtime.sleep if runtime is not None and runtime.sleep is not None else asyncio.sleep
    await sleeper(seconds)


async def apply_preflight(
    docs: list[PolicyDocument], req: PolicyRequest, runtime: PolicyRuntime | None = None
) -> ResponseSpec | None:
    """Answer a CORS preflight from the in-scope `cors` policies.

    Returns None when no `cors` policy is in scope (the caller then treats the
    request as an ordinary OPTIONS). Only cors is evaluated; the other policies
    run on the approved request.
    """
    origin = _header_ci(req.headers, "origin") or ""
    policies = [step for _, step in _effective_section_steps(docs, "inbound") if isinstance(step, Cors)]
    if not policies:
        return None
    for policy in policies:
        if policy._origin_matches(origin):
            return ResponseSpec(status_code=200, headers=policy.preflight_headers(origin, req, runtime))
        if policy._terminates_unmatched(req, runtime):
            break
    return ResponseSpec(status_code=200, headers={})


@dataclass(frozen=True)
class SetBackendService(PolicyNode):
    base_url: str | None = None
    backend_id: str | None = None

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        resolved_backend_id = render_policy_value(self.backend_id or "", req, runtime) if self.backend_id else None
        resolved_base_url = render_policy_value(self.base_url or "", req, runtime) if self.base_url else None

        if resolved_backend_id:
            req.variables["selected_backend_id"] = resolved_backend_id
            if runtime and runtime.gateway_config:
                gateway_config = runtime.gateway_config
                backend = gateway_config.backends.get(resolved_backend_id)
                # A workspace backend is invisible outside its workspace, which
                # also covers backend IDs chosen by a policy expression.
                if backend is None or not backend_visible_to_api(
                    gateway_config, resolved_backend_id, str(req.variables.get("api_id") or "") or None
                ):
                    raise HTTPException(status_code=500, detail=f"Unknown backend: {resolved_backend_id}")
                req.variables["selected_backend_url"] = backend.url
            if runtime and runtime.trace is not None:
                runtime.trace.selected_backend = {"backend_id": resolved_backend_id}
            _record_step(runtime, "set-backend-service", {"backend_id": resolved_backend_id})
            return None

        if not resolved_base_url:
            raise HTTPException(status_code=500, detail="set-backend-service requires backend-id or base-url")
        previous = str(req.variables.get("selected_backend_url") or req.variables.get("_api_service_url") or "")
        req.variables["selected_backend_url"] = resolved_base_url
        if previous:
            api_path = "/" + str((req.variables.get("_expression_api") or {}).get("Path") or "").strip("/")
            operation_path = req.path.removeprefix(api_path) if api_path != "/" else req.path
            changed = trace_entries.backend_url_changed(previous, resolved_base_url, resolved_base_url + operation_path)
            _record_entry(runtime, req, "set-backend-service", changed)
        if runtime and runtime.trace is not None:
            runtime.trace.selected_backend = {"base_url": resolved_base_url}
        _record_step(runtime, "set-backend-service", {"base_url": resolved_base_url})
        return None


@dataclass(frozen=True)
class ForwardRequest(PolicyNode):
    """Configure the backend forward operation for this policy request."""

    timeout: str | None = None
    timeout_ms: str | None = None
    follow_redirects: str | None = None
    buffer_request_body: str | None = None
    buffer_response: str | None = None
    fail_on_error_status_code: str | None = None
    http_version: str | None = None

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        if self.timeout_ms is not None:
            timeout_seconds = _policy_float(self.timeout_ms, req, runtime) / 1000
        else:
            timeout_seconds = _policy_float(self.timeout, req, runtime, default=300.0)
        if timeout_seconds < 0:
            raise HTTPException(status_code=500, detail="forward-request timeout must be non-negative")

        http_version = render_policy_value(self.http_version or "1", req, runtime).strip().lower()
        if http_version not in {"1", "2", "2or1"}:
            raise HTTPException(status_code=500, detail=f"Unsupported forward-request http-version: {http_version}")

        req.variables["_forward_request_timeout_seconds"] = timeout_seconds
        req.variables["_forward_request_follow_redirects"] = _policy_bool(
            self.follow_redirects, req, runtime, default=False
        )
        req.variables["_forward_request_buffer_request_body"] = _policy_bool(
            self.buffer_request_body, req, runtime, default=False
        )
        req.variables["_forward_request_buffer_response"] = _policy_bool(
            self.buffer_response, req, runtime, default=True
        )
        req.variables["_forward_request_fail_on_error_status_code"] = _policy_bool(
            self.fail_on_error_status_code, req, runtime, default=False
        )
        req.variables["_forward_request_http_version"] = http_version
        req.variables["_forward_request_present"] = True
        _record_step(
            runtime,
            "forward-request",
            {
                "timeout_seconds": timeout_seconds,
                "follow_redirects": req.variables["_forward_request_follow_redirects"],
                "buffer_request_body": req.variables["_forward_request_buffer_request_body"],
                "buffer_response": req.variables["_forward_request_buffer_response"],
                "fail_on_error_status_code": req.variables["_forward_request_fail_on_error_status_code"],
                "http_version": http_version,
            },
        )
        return None


@dataclass(frozen=True)
class SendRequest(PolicyNode):
    mode: str
    response_variable_name: str
    timeout: str | None = None
    ignore_error: bool = False
    url: str | None = None
    method: str | None = None
    headers: list[SetHeader] = field(default_factory=list)
    body: str | None = None
    authentication_certificate_thumbprint: str | None = None
    authentication_managed_identity_resource: str | None = None
    authentication_managed_identity_client_id: str | None = None
    authentication_managed_identity_output_token_variable_name: str | None = None
    authentication_managed_identity_ignore_error: bool = False

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        raise RuntimeError("send-request must be executed through apply_async")

    def _build_callout_request(
        self, req: PolicyRequest, runtime: PolicyRuntime | None
    ) -> tuple[str, str, PolicyRequest]:
        """Assemble the outbound call: its URL, method, headers and body.

        `mode="copy"` starts from the inbound request; anything else starts from
        an empty GET. Either way the policy's own set-header and set-body nodes
        are applied on top.
        """
        mode = (render_policy_value(self.mode, req, runtime) or "new").lower()
        if mode not in {"new", "copy"}:
            raise HTTPException(status_code=500, detail="send-request mode must be new or copy")
        copying = mode == "copy"

        url = str(req.variables.get("original_request_url") or "") if copying else ""
        if self.url is not None:
            url = render_policy_value(self.url, req, runtime)
        if not url:
            raise HTTPException(status_code=500, detail="send-request requires set-url")

        method = req.method if copying else "GET"
        if self.method is not None:
            method = render_policy_value(self.method, req, runtime).upper()

        temp_req = PolicyRequest(
            method=req.method,
            path=req.path,
            query=dict(req.query),
            headers=dict(req.headers) if copying else {},
            variables={
                key: value for key, value in req.variables.items() if not key.startswith("_authentication_certificate_")
            },
            body=req.body if copying and not req.in_outbound else b"",
            section=req.section,
        )
        expression_headers = temp_req.variables.get("_request_headers")
        if isinstance(expression_headers, MultiValueMap):
            temp_req.variables["_request_headers"] = expression_headers.copy()
        for header in self.headers:
            header.apply(temp_req, runtime)
        if self.body is not None:
            temp_req.body = render_policy_value(self.body, req, runtime).encode("utf-8")

        self._apply_callout_authentication(temp_req, req, runtime)
        return url, method, temp_req

    def _apply_callout_authentication(
        self, temp_req: PolicyRequest, req: PolicyRequest, runtime: PolicyRuntime | None
    ) -> None:
        """Apply local adaptations for callout authentication policies."""
        if self.authentication_managed_identity_resource is not None:
            resource = render_policy_value(self.authentication_managed_identity_resource, req, runtime)
            if not resource:
                if self.authentication_managed_identity_output_token_variable_name:
                    req.variables[self.authentication_managed_identity_output_token_variable_name] = None
                if self.authentication_managed_identity_ignore_error:
                    return
                raise HTTPException(status_code=500, detail="send-request managed identity token acquisition failed")
            token = self._callout_identity_token(resource, runtime)
            if token is None:
                return
            temp_req.headers["authorization"] = f"Bearer {token}"
            if self.authentication_managed_identity_output_token_variable_name:
                req.variables[self.authentication_managed_identity_output_token_variable_name] = token
                _record_variable_write(
                    runtime,
                    self.authentication_managed_identity_output_token_variable_name,
                    token,
                    "send-request",
                )
        if self.authentication_certificate_thumbprint is not None:
            AuthenticationCertificate(thumbprint=self.authentication_certificate_thumbprint).apply(temp_req, runtime)

    def _callout_identity_token(self, resource, runtime):
        try:
            return issue_local_managed_identity_token(
                resource,
                self.authentication_managed_identity_client_id,
                config=runtime.gateway_config if runtime else None,
            )
        except HTTPException:
            if self.authentication_managed_identity_ignore_error:
                return None
            raise

    def _response_variable_name(self, req: PolicyRequest, runtime: PolicyRuntime | None) -> str:
        name = render_policy_value(self.response_variable_name, req, runtime).strip()
        if not name:
            raise HTTPException(status_code=500, detail="send-request response-variable-name evaluated to empty")
        return name

    def _record_ignored_error(
        self, req: PolicyRequest, runtime: PolicyRuntime | None, *, url: str, method: str, exc: Exception
    ) -> None:
        """Record a failed callout the policy asked to tolerate."""
        response_variable_name = self._response_variable_name(req, runtime)
        req.variables[response_variable_name] = None
        _record_variable_write(runtime, response_variable_name, None, "send-request")
        _record_send_request(
            runtime,
            {
                "url": url,
                "method": method,
                "status": "ignored-error",
                "error": str(exc),
                "response_variable_name": response_variable_name,
            },
        )

    async def apply_async(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        """Make a side call and store its response in a policy variable."""
        if runtime is None or runtime.http_client is None:
            raise HTTPException(status_code=500, detail="send-request requires an HTTP client")

        url, method, temp_req = self._build_callout_request(req, runtime)
        timeout = float(render_policy_value(self.timeout or "60", req, runtime)) if self.timeout else 60.0

        try:
            callout_client = runtime.http_client
            if runtime.tls_client_pool is not None and runtime.gateway_config is not None:
                from app.certificate_security import selected_backend_certificate
                from app.config import BackendConfig

                backend = BackendConfig(url=url)
                certificate = selected_backend_certificate(backend, temp_req.variables, runtime.gateway_config)
                callout_client = runtime.tls_client_pool.client_for(backend, callout_client, certificate)
            response = await callout_client.request(
                method,
                url,
                headers=[
                    (key, value) for key, value in temp_req.headers.as_header_pairs() if key.lower() != "content-length"
                ],
                content=temp_req.body,
                timeout=timeout,
            )
        except httpx.RequestError as exc:
            if not self.ignore_error:
                raise PolicyConnectionError(exc, policy="send-request") from exc
            self._record_ignored_error(req, runtime, url=url, method=method, exc=exc)
            return None

        callout = CalloutResponse(
            status_code=response.status_code,
            headers=dict(response.headers),
            content=response.content,
            reason=response.reason_phrase,
        )
        response_variable_name = self._response_variable_name(req, runtime)
        req.variables[response_variable_name] = callout
        _record_variable_write(runtime, response_variable_name, callout, "send-request")
        code_name = trace_entries.status_name(response.status_code)
        if code_name:
            sent = trace_entries.request_sent(
                method=method,
                url=url,
                variable=response_variable_name,
                code_name=code_name,
                reason=response.reason_phrase,
                headers=list(response.headers.items()),
            )
            _record_entry(runtime, req, "send-request", sent)
        _record_send_request(
            runtime,
            {
                "url": url,
                "method": method,
                "status_code": response.status_code,
                "response_variable_name": response_variable_name,
            },
        )
        return None


def _parse_set_backend_service(el: Element) -> SetBackendService:
    service_fabric = sorted(name for name in el.attrib if name.startswith("sf-"))
    if service_fabric:
        raise HTTPException(
            status_code=500,
            detail=f"set-backend-service Service Fabric attributes are unsupported: {service_fabric[0]}",
        )
    base_url = el.attrib.get("base-url")
    backend_id = el.attrib.get("backend-id")
    if not base_url and not backend_id:
        raise HTTPException(status_code=500, detail="set-backend-service requires backend-id or base-url")
    return SetBackendService(base_url=base_url, backend_id=backend_id)


def _parse_forward_request(el: Element) -> ForwardRequest:
    timeout = el.attrib.get("timeout")
    timeout_ms = el.attrib.get("timeout-ms")
    if timeout is not None and timeout_ms is not None:
        raise HTTPException(status_code=500, detail="forward-request cannot specify both timeout and timeout-ms")
    return ForwardRequest(
        timeout=timeout,
        timeout_ms=timeout_ms,
        follow_redirects=el.attrib.get("follow-redirects"),
        buffer_request_body=el.attrib.get("buffer-request-body"),
        buffer_response=el.attrib.get("buffer-response"),
        fail_on_error_status_code=el.attrib.get("fail-on-error-status-code"),
        http_version=el.attrib.get("http-version"),
    )


def _required_send_request_child(el: Element, tag: str) -> None:
    child = el.find(tag)
    if child is None or not _text_or_empty(child):
        raise HTTPException(status_code=500, detail="send-request mode=new requires set-url and set-method")


def _validate_send_request_shape(el: Element, mode: str) -> None:
    if not is_apim_expression(mode) and mode.lower() not in {"new", "copy"}:
        raise HTTPException(status_code=500, detail="send-request mode must be new or copy")
    if not is_apim_expression(mode) and mode.lower() == "new":
        _required_send_request_child(el, "set-url")
        _required_send_request_child(el, "set-method")
    if el.find("proxy") is not None:
        # Learn specifies that proxy routes the callout but not how a shared
        # client should apply per-policy proxy credentials; reject rather than
        # silently dropping the documented child.
        raise HTTPException(status_code=500, detail="send-request proxy is unsupported by the simulator")
    auth_cert_el = el.find("authentication-certificate")
    if auth_cert_el is not None and not auth_cert_el.attrib.get("thumbprint"):
        raise HTTPException(status_code=500, detail="send-request authentication-certificate requires thumbprint")
    auth_mi_el = el.find("authentication-managed-identity")
    if auth_mi_el is not None and not auth_mi_el.attrib.get("resource"):
        raise HTTPException(status_code=500, detail="send-request authentication-managed-identity requires resource")


def _parse_send_request(el: Element) -> SendRequest:
    response_variable_name = (el.attrib.get("response-variable-name") or "").strip()
    if not response_variable_name:
        raise HTTPException(status_code=500, detail="send-request missing response-variable-name")
    mode = str(el.attrib.get("mode") or "new").strip()
    _validate_send_request_shape(el, mode)
    auth_cert_el = el.find("authentication-certificate")
    auth_mi_el = el.find("authentication-managed-identity")
    return SendRequest(
        mode=mode,
        response_variable_name=response_variable_name,
        timeout=el.attrib.get("timeout"),
        ignore_error=str(el.attrib.get("ignore-error") or "false").lower() == "true",
        url=_text_or_empty(el.find("set-url")) if el.find("set-url") is not None else None,
        method=_text_or_empty(el.find("set-method")) if el.find("set-method") is not None else None,
        headers=[_parse_set_header(item) for item in el.findall("set-header")],
        body=(_parse_set_body(body_el).value if (body_el := el.find("set-body")) is not None else None),
        authentication_certificate_thumbprint=(
            str(auth_cert_el.attrib.get("thumbprint"))
            if auth_cert_el is not None and auth_cert_el.attrib.get("thumbprint")
            else None
        ),
        authentication_managed_identity_resource=(
            str(auth_mi_el.attrib.get("resource"))
            if auth_mi_el is not None and auth_mi_el.attrib.get("resource")
            else None
        ),
        authentication_managed_identity_client_id=(
            _static_policy_name(auth_mi_el, "client-id", "send-request authentication-managed-identity")
            if auth_mi_el is not None
            else None
        ),
        authentication_managed_identity_output_token_variable_name=(
            _static_policy_name(
                auth_mi_el,
                "output-token-variable-name",
                "send-request authentication-managed-identity",
            )
            if auth_mi_el is not None
            else None
        ),
        authentication_managed_identity_ignore_error=(
            str(auth_mi_el.attrib.get("ignore-error") or "false").lower() == "true" if auth_mi_el is not None else False
        ),
    )


def _resolve_policy_tree_named_values(root: Element, config: GatewayConfig) -> None:
    """Apply APIM named values to every policy attribute and text node."""
    for element in root.iter():
        element.attrib.update(
            {name: resolve_named_values_in_text(value, config) for name, value in element.attrib.items()}
        )
        if element.text is not None:
            element.text = resolve_named_values_in_text(element.text, config)
        if element.tail is not None:
            element.tail = resolve_named_values_in_text(element.tail, config)


def _parse_choose(
    el: Element,
    *,
    policy_fragments: dict[str, str],
    section_name: str,
    seen_fragments: set[str],
    path: str,
    path_component: str,
    in_fragment: bool,
) -> Choose:
    when_elements = el.findall("when")
    if not when_elements:
        raise HTTPException(status_code=500, detail="choose requires at least one when")
    branches: list[tuple[Condition, list[PolicyNode]]] = []
    choose_path = path or path_component
    for index, when in enumerate(when_elements, start=1):
        cond = parse_condition(when.attrib.get("condition"))
        steps = _parse_children(
            list(when),
            policy_fragments=policy_fragments,
            section_name=section_name,
            seen_fragments=set(seen_fragments),
            allow_base=False,
            path_prefix=f"{choose_path}\\when[{index}]",
            in_fragment=in_fragment,
        )
        branches.append((cond, steps))
    otherwise_el = el.find("otherwise")
    otherwise_steps = (
        _parse_children(
            list(otherwise_el),
            policy_fragments=policy_fragments,
            section_name=section_name,
            seen_fragments=set(seen_fragments),
            allow_base=False,
            path_prefix=f"{choose_path}\\otherwise[1]",
            in_fragment=in_fragment,
        )
        if otherwise_el is not None
        else []
    )
    return Choose(branches=branches, otherwise=otherwise_steps)


def _parse_retry_condition(raw: str | None) -> Condition:
    raw_condition = (raw or "").strip()
    if not raw_condition:
        raise HTTPException(status_code=500, detail="retry requires condition")
    if raw_condition.lower() in {"true", "false"}:
        return BooleanConstant(value=raw_condition.lower() == "true")
    if raw_condition.startswith("@"):
        return ExpressionCondition(expression=raw_condition)
    raise HTTPException(status_code=500, detail=f"Unsupported retry condition: {raw_condition}")


def _retry_wraps_forward(steps: list[PolicyNode]) -> bool:
    """Whether a retry contains forward-request, rejecting children the pipeline can't re-run."""
    nested = list(_iter_policy_nodes(steps))
    if not any(isinstance(node, ForwardRequest) for node in nested):
        return False
    # The pipeline re-runs these children after each forward. A response a
    # child returns at that point has no path back to the caller yet.
    if any(isinstance(node, ReturnResponse | MockResponse) for node in nested):
        raise HTTPException(
            status_code=500,
            detail="return-response inside a retry that wraps forward-request is not supported",
        )
    if any(isinstance(node, Retry) and node.wraps_forward for node in nested):
        raise HTTPException(status_code=500, detail="Only one retry may wrap forward-request")
    return True


def _parse_retry(
    el: Element,
    *,
    policy_fragments: dict[str, str],
    section_name: str,
    seen_fragments: set[str],
    path: str,
    in_fragment: bool,
) -> Retry:
    """Parse `<retry>`; condition, count and interval are required."""
    condition = _parse_retry_condition(el.attrib.get("condition"))
    for required in ("count", "interval"):
        if not (el.attrib.get(required) or "").strip():
            raise HTTPException(status_code=500, detail=f"retry requires {required}")
    steps = _parse_children(
        list(el),
        policy_fragments=policy_fragments,
        section_name=section_name,
        seen_fragments=set(seen_fragments),
        allow_base=False,
        path_prefix=path,
        in_fragment=in_fragment,
    )
    wraps_forward = _retry_wraps_forward(steps)
    return Retry(
        condition=condition,
        count=el.attrib["count"],
        interval=el.attrib["interval"],
        steps=steps,
        max_interval=el.attrib.get("max-interval"),
        delta=el.attrib.get("delta"),
        first_fast_retry=el.attrib.get("first-fast-retry"),
        wraps_forward=wraps_forward,
    )


def _fragment_elements(xml: str, *, section_name: str) -> list[Element]:
    try:
        root = parse_policy_xml(xml)
    except ElementTree.ParseError:
        try:
            root = parse_policy_xml(f"<fragment>{xml}</fragment>")
        except ElementTree.ParseError as exc:
            raise HTTPException(status_code=500, detail="Invalid policy fragment XML") from exc

    if root.tag == "policies" or root.tag in {"inbound", "backend", "outbound", "on-error"}:
        raise HTTPException(status_code=500, detail="policy fragment cannot contain policy sections")
    if root.tag == "fragment":
        if any(child.tag in {"inbound", "backend", "outbound", "on-error"} for child in root):
            raise HTTPException(status_code=500, detail="policy fragment cannot contain policy sections")
        return list(root)
    return [root]


def _expand_inspection_fragments(parent: Element, fragments: dict[str, str], config: GatewayConfig | None) -> None:
    children: list[Element] = []
    for child in list(parent):
        if child.tag == "include-fragment":
            fragment_id = child.attrib.get("fragment-id", "")
            if config is not None:
                fragment_id = resolve_named_values_in_text(fragment_id, config)
            fragment = fragments.get(fragment_id)
            if fragment is None:
                raise HTTPException(status_code=500, detail=f"Unknown policy fragment: {fragment_id}")
            children.extend(_fragment_elements(fragment, section_name=""))
        else:
            _expand_inspection_fragments(child, fragments, config)
            children.append(child)
    parent[:] = children


def expand_policy_fragments_xml(xml: str, fragments: dict[str, str], config: GatewayConfig | None = None) -> str:
    """Expand includes for Calculate effective policy after policy validation.

    Microsoft documents that this view displays included fragment content:
    https://learn.microsoft.com/en-us/azure/api-management/policy-fragments
    """
    root = parse_policy_xml(xml)
    _expand_inspection_fragments(root, fragments, config)
    return ElementTree.tostring(root, encoding="unicode")


def _parse_children(
    children: list[Element],
    *,
    policy_fragments: dict[str, str],
    section_name: str,
    seen_fragments: set[str],
    allow_base: bool = True,
    path_prefix: str = "",
    in_fragment: bool = False,
) -> list[PolicyNode]:
    out: list[PolicyNode] = []
    occurrences: dict[str, int] = {}
    for child in children:
        occurrences[child.tag] = occurrences.get(child.tag, 0) + 1
        # APIM's base marker controls the containing section; it is not a
        # policy statement that can be deferred inside choose branches.
        if child.tag == "base" and not allow_base:
            raise HTTPException(status_code=500, detail="base element is only allowed directly inside a policy section")
        if in_fragment and child.tag in {"base", "include-fragment"}:
            detail = "base" if child.tag == "base" else "another fragment"
            raise HTTPException(status_code=500, detail=f"policy fragment cannot contain {detail}")
        if child.tag == "include-fragment":
            out.extend(
                _parse_included_fragment(
                    child,
                    policy_fragments=policy_fragments,
                    section_name=section_name,
                    seen_fragments=seen_fragments,
                    allow_base=allow_base,
                    path_prefix=path_prefix,
                )
            )
            continue
        component = f"{child.tag}[{occurrences[child.tag]}]"
        path = f"{path_prefix}\\{component}" if path_prefix else ""
        out.append(
            _parse_node(
                child,
                policy_fragments=policy_fragments,
                section_name=section_name,
                seen_fragments=seen_fragments,
                path=path,
                path_component=component,
                in_fragment=in_fragment,
            )
        )
    return out


def _parse_included_fragment(
    child: Element,
    *,
    policy_fragments: dict[str, str],
    section_name: str,
    seen_fragments: set[str],
    allow_base: bool,
    path_prefix: str,
) -> list[PolicyNode]:
    if not (child.attrib.get("fragment-id") or "").strip():
        raise HTTPException(status_code=500, detail="include-fragment requires fragment-id")
    _reject_unknown_attributes(child, {"fragment-id"}, "include-fragment")
    fragment_id = (child.attrib.get("fragment-id") or "").strip()
    if is_apim_expression(fragment_id):
        raise HTTPException(status_code=500, detail="include-fragment fragment-id does not allow expressions")
    if fragment_id in seen_fragments:
        raise HTTPException(status_code=500, detail=f"Circular policy fragment include: {fragment_id}")
    fragment_xml = policy_fragments.get(fragment_id)
    if fragment_xml is None:
        raise HTTPException(status_code=500, detail=f"Unknown policy fragment: {fragment_id}")
    return _parse_children(
        _fragment_elements(fragment_xml, section_name=section_name),
        policy_fragments=policy_fragments,
        section_name=section_name,
        seen_fragments=seen_fragments | {fragment_id},
        allow_base=allow_base,
        path_prefix=path_prefix,
        in_fragment=True,
    )


# Policy elements whose parser needs nothing but the element itself. Some Azure
# elements have two spellings (the vendor-neutral `llm-*` and the older
# `azure-openai-*`); both map to the same parser rather than to two nodes.
_ELEMENT_PARSERS: dict[str, Callable[[Element], PolicyNode]] = {
    "set-header": _parse_set_header,
    "authentication-basic": _parse_authentication_basic,
    "authentication-managed-identity": _parse_authentication_managed_identity,
    "authentication-certificate": _parse_authentication_certificate,
    "set-variable": _parse_set_variable,
    "set-query-parameter": _parse_set_query_parameter,
    "set-body": _parse_set_body,
    "rewrite-uri": _parse_rewrite_uri,
    "check-header": _parse_check_header,
    "ip-filter": _parse_ip_filter,
    "cors": _parse_cors,
    "rate-limit": _parse_rate_limit,
    "rate-limit-by-key": _parse_rate_limit_by_key,
    "quota": _parse_quota,
    "quota-by-key": _parse_quota_by_key,
    "llm-token-limit": _parse_llm_token_limit,
    "azure-openai-token-limit": _parse_llm_token_limit,
    "llm-emit-token-metric": _parse_llm_emit_token_metric,
    "azure-openai-emit-token-metric": _parse_llm_emit_token_metric,
    "emit-metric": _parse_emit_metric,
    "validate-content": _parse_validate_content,
    "validate-parameters": _parse_validate_parameters,
    "validate-headers": _parse_validate_headers,
    "validate-status-code": _parse_validate_status_code,
    "cache-lookup": _parse_cache_lookup,
    "cache-store": _parse_cache_store,
    "cache-lookup-value": _parse_cache_lookup_value,
    "cache-store-value": _parse_cache_store_value,
    "cache-remove-value": _parse_cache_remove_value,
    "return-response": _parse_return_response,
    "mock-response": _parse_mock_response,
    "validate-jwt": _parse_validate_jwt,
    "validate-azure-ad-token": _parse_validate_azure_ad_token,
    "set-backend-service": _parse_set_backend_service,
    "forward-request": _parse_forward_request,
    "send-request": _parse_send_request,
}

# Elements that carry no attributes worth reading.
_CONSTANT_ELEMENTS: dict[str, Callable[[], PolicyNode]] = {
    "base": NoOp,
}


def _refuse_mistyped_expressions(el: Element) -> None:
    """Fail the policy as a live gateway's compiler would for an expression of the wrong type."""
    problem = element_type_error(el)
    if problem:
        raise HTTPException(status_code=500, detail=problem)


def _parse_node(
    el: Element,
    *,
    policy_fragments: dict[str, str],
    section_name: str,
    seen_fragments: set[str],
    path: str,
    path_component: str,
    in_fragment: bool,
) -> PolicyNode:
    """One policy element to one node.

    `choose` and `retry` are the only elements that contain other elements, so
    they are the only ones that need the fragment table and the recursion guard.
    """
    tag = el.tag
    catalogued = policy_element(tag)
    if catalogued is None:
        raise HTTPException(500, f"Unsupported policy element: {tag}")
    if section_name not in catalogued.sections:
        if tag == "forward-request":
            raise HTTPException(status_code=500, detail="forward-request is only supported in the backend section")
        raise HTTPException(status_code=500, detail=f"{tag} is not allowed in {section_name} section")
    _refuse_mistyped_expressions(el)
    constant = _CONSTANT_ELEMENTS.get(tag)
    if constant is not None:
        return _annotate_policy_node(constant(), policy_id=el.attrib.get("id"), path=path)
    if tag == "choose":
        node = _parse_choose(
            el,
            policy_fragments=policy_fragments,
            section_name=section_name,
            seen_fragments=seen_fragments,
            path=path,
            path_component=path_component,
            in_fragment=in_fragment,
        )
        return _annotate_policy_node(node, policy_id=el.attrib.get("id"), path=path)
    if tag == "retry":
        node = _parse_retry(
            el,
            policy_fragments=policy_fragments,
            section_name=section_name,
            seen_fragments=seen_fragments,
            path=path or path_component,
            in_fragment=in_fragment,
        )
        return _annotate_policy_node(node, policy_id=el.attrib.get("id"), path=path)
    parser = _ELEMENT_PARSERS.get(tag)
    if parser is None:
        return _parse_extension(el, path)

    return _annotate_policy_node(parser(el), policy_id=el.attrib.get("id"), path=path)


def _extension_parsers() -> tuple[Any, ...]:
    from app.diagnostic_logging import parse_trace_policy
    from app.policy_certificates import parse_certificate_policy
    from app.policy_content_safety import parse_content_safety_policy
    from app.policy_messaging import parse_messaging_policy
    from app.policy_semantic_cache import parse_semantic_cache_policy
    from app.policy_transforms import parse_transform_policy
    from app.policy_xml_json import parse_xml_json_policy

    return (
        parse_certificate_policy,
        parse_messaging_policy,
        parse_transform_policy,
        parse_xml_json_policy,
        parse_trace_policy,
        parse_content_safety_policy,
        parse_semantic_cache_policy,
    )


def _parse_extension(el, path):
    try:
        node = None
        for parser in _extension_parsers():
            node = parser(el)
            if node is not None:
                break
    except ValueError as exc:
        raise HTTPException(500, str(exc)) from exc
    if node is None:
        raise HTTPException(500, f"Unsupported policy element: {el.tag}")
    return _annotate_policy_node(node, policy_id=el.attrib.get("id"), path=path)


def _iter_policy_nodes(nodes: list[PolicyNode]) -> Iterator[PolicyNode]:
    for node in nodes:
        yield node
        if isinstance(node, Choose):
            for _condition, steps in node.branches:
                yield from _iter_policy_nodes(steps)
            yield from _iter_policy_nodes(node.otherwise)
        if isinstance(node, Retry):
            yield from _iter_policy_nodes(node.steps)


def _validate_section_structure(name: str, nodes: list[PolicyNode]) -> None:
    non_base = [node for node in nodes if not isinstance(node, NoOp)]
    if name == "backend" and len(non_base) > 1:
        raise HTTPException(status_code=500, detail="backend section allows only one policy element")
    counts = Counter(element_name(node) for node in _iter_policy_nodes(non_base))
    for element in CATALOGUE:
        if element.once_per_section and counts[element.name] > 1:
            raise HTTPException(status_code=500, detail=f"{element.name} can be used only once per section")


def _resolve_policy_fragment_named_values(policy_fragments: dict[str, str], config: GatewayConfig) -> dict[str, str]:
    resolved: dict[str, str] = {}
    for fragment_id, fragment_xml in policy_fragments.items():
        validate_named_value_references(fragment_xml, config)
        try:
            root = parse_policy_xml(fragment_xml)
        except ElementTree.ParseError:
            try:
                root = parse_policy_xml(f"<fragment>{fragment_xml}</fragment>")
            except ElementTree.ParseError:
                resolved[fragment_id] = fragment_xml
                continue
        _resolve_policy_tree_named_values(root, config)
        resolved[fragment_id] = ElementTree.tostring(root, encoding="unicode")
    return resolved


def parse_policies_xml(
    xml: str,
    *,
    policy_fragments: dict[str, str] | None = None,
    gateway_config: GatewayConfig | None = None,
) -> PolicyDocument:
    if gateway_config is not None:
        validate_named_value_references(xml, gateway_config)
        policy_fragments = _resolve_policy_fragment_named_values(policy_fragments or {}, gateway_config)
    try:
        root = parse_policy_xml(xml)
    except ElementTree.ParseError as exc:
        raise HTTPException(status_code=500, detail="Invalid policies XML") from exc
    if root.tag != "policies":
        raise HTTPException(status_code=500, detail="Policies XML must have <policies> root")
    if gateway_config is not None:
        _resolve_policy_tree_named_values(root, gateway_config)

    fragments = policy_fragments or {}
    sections_present: set[str] = set()

    def section(name: str) -> list[PolicyNode]:
        sec = root.find(name)
        if sec is None:
            return []
        sections_present.add(name)
        nodes = _parse_children(list(sec), policy_fragments=fragments, section_name=name, seen_fragments=set())
        _validate_section_structure(name, nodes)
        return nodes

    return PolicyDocument(
        inbound=section("inbound"),
        backend=section("backend"),
        outbound=section("outbound"),
        on_error=section("on-error"),
        sections_present=frozenset(sections_present),
        named_values_resolved=gateway_config is not None,
    )


async def _apply_steps_async(
    steps: list[PolicyNode],
    req: PolicyRequest,
    runtime: PolicyRuntime | None = None,
) -> ResponseSpec | None:
    for step in steps:
        _set_policy_execution_context(req, step)
        out = await step.apply_async(req, runtime)
        if out is not None:
            return out
    return None


def _set_policy_execution_context(req: PolicyRequest, step: PolicyNode) -> None:
    req.variables["_policy_step"] = element_name(step)
    req.variables["_policy_path"] = str(getattr(step, "_policy_path", "") or "")
    req.variables["_policy_id"] = str(getattr(step, "_policy_id", "") or "")


ScopedStep = tuple[str, PolicyNode]


def _replace_base_steps(local: list[PolicyNode], parent: list[ScopedStep], scope: str) -> list[ScopedStep]:
    """Replace each direct base marker with the effective parent steps."""
    out: list[ScopedStep] = []
    for step in local:
        if isinstance(step, NoOp):
            out.extend(parent)
        else:
            out.append((scope, step))
    return out


def _effective_section_steps(docs: list[PolicyDocument], section_name: str) -> list[ScopedStep]:
    """Resolve one section across the broad-to-narrow document stack.

    Each step keeps the scope of the document that authored it.
    """
    effective: list[ScopedStep] = []
    section_key = "on-error" if section_name == "on_error" else section_name
    for doc in docs:
        # A section present without base drops the parent. An omitted section
        # is taken as the default, which Learn says includes base in every
        # section; the page doesn't state the omitted case outright.
        # https://learn.microsoft.com/en-us/azure/api-management/set-edit-policies
        if section_key not in doc.sections_present:
            continue
        local = getattr(doc, section_name.replace("-", "_"))
        if any(isinstance(step, NoOp) for step in local):
            effective = _replace_base_steps(local, effective, doc.scope)
        else:
            effective = [(doc.scope, step) for step in local]
    return effective


async def _apply_section_async(
    docs: list[PolicyDocument],
    section_name: str,
    req: PolicyRequest,
    runtime: PolicyRuntime | None = None,
) -> ResponseSpec | None:
    if runtime is not None:
        runtime.policy_named_values_resolved = bool(docs) and all(doc.named_values_resolved for doc in docs)
    for scope, step in _effective_section_steps(docs, section_name):
        req.variables["_policy_scope"] = scope
        _set_policy_execution_context(req, step)
        out = await step.apply_async(req, runtime)
        if out is not None:
            return out
    return None


def _reads_response_body(step: PolicyNode) -> bool:
    if isinstance(step, Choose):
        nested = [item for _cond, steps in step.branches for item in steps] + list(step.otherwise)
        return any(_reads_response_body(item) for item in nested)
    if isinstance(step, Retry):
        return any(_reads_response_body(item) for item in step.steps)
    from app.policy_content_safety import LlmContentSafety
    from app.policy_messaging import LogToEventHub, SendOneWayRequest, SendServiceBusMessage
    from app.policy_semantic_cache import LlmSemanticCacheStore
    from app.policy_transforms import FindAndReplace
    from app.policy_xml_json import JsonToXml, XmlToJson

    return isinstance(
        step,
        SetBody
        | ValidateContent
        | FindAndReplace
        | XmlToJson
        | JsonToXml
        | LogToEventHub
        | SendServiceBusMessage
        | SendOneWayRequest
        | LlmContentSafety
        | LlmSemanticCacheStore,
    )


def outbound_reads_response_body(docs: list[PolicyDocument]) -> bool:
    """Whether an outbound step needs the response body in memory.

    Streaming leaves the body unread, so set-body and validate-content would see
    nothing unless the gateway buffers first.
    """
    return any(_reads_response_body(step) for _scope, step in _effective_section_steps(docs, "outbound"))


async def apply_inbound_async(
    docs: list[PolicyDocument],
    req: PolicyRequest,
    runtime: PolicyRuntime | None = None,
) -> ResponseSpec | None:
    req.section = "inbound"
    return await _apply_section_async(docs, "inbound", req, runtime)


async def apply_backend_async(
    docs: list[PolicyDocument],
    req: PolicyRequest,
    runtime: PolicyRuntime | None = None,
) -> ResponseSpec | None:
    req.section = "backend"
    if runtime is not None:
        for name, value in runtime.backend_variable_initializers:
            req.variables[name] = value
            _record_variable_write(runtime, name, value, "llm-token-limit")
        runtime.backend_variable_initializers.clear()
    return await _apply_section_async(docs, "backend", req, runtime)


async def apply_outbound_async(
    docs: list[PolicyDocument],
    req: PolicyRequest,
    runtime: PolicyRuntime | None = None,
) -> ResponseSpec | None:
    """Run the outbound section; a returned spec replaces the response.

    return-response and mock-response are valid in outbound and end the section.
    https://learn.microsoft.com/en-us/azure/api-management/return-response-policy
    """
    req.section = "outbound"
    return await _apply_section_async(docs, "outbound", req, runtime)


async def apply_on_error_async(
    docs: list[PolicyDocument],
    req: PolicyRequest,
    runtime: PolicyRuntime | None = None,
) -> ResponseSpec | None:
    req.section = "on-error"
    return await _apply_section_async(docs, "on_error", req, runtime)


def finalize_deferred_actions(req: PolicyRequest, runtime: PolicyRuntime | None = None) -> None:
    if runtime is None or not runtime.deferred_actions:
        apply_pending_response_headers(req, _response_header_target(req))
        return
    actions = list(runtime.deferred_actions)
    runtime.deferred_actions.clear()
    for action in actions:
        action.finalize(req, runtime)
    apply_pending_response_headers(req, _response_header_target(req))


def apply_inbound(
    docs: list[PolicyDocument], req: PolicyRequest, runtime: PolicyRuntime | None = None
) -> ResponseSpec | None:
    return asyncio.run(apply_inbound_async(docs, req, runtime))


def apply_backend(
    docs: list[PolicyDocument], req: PolicyRequest, runtime: PolicyRuntime | None = None
) -> ResponseSpec | None:
    return asyncio.run(apply_backend_async(docs, req, runtime))


def apply_outbound(
    docs: list[PolicyDocument],
    *,
    headers: dict[str, str],
    variables: dict[str, Any] | None = None,
    response_status_code: int | None = None,
    response_body: bytes = b"",
    response_media_type: str | None = None,
    runtime: PolicyRuntime | None = None,
) -> None:
    req = PolicyRequest(
        method="GET",
        path="/",
        query={},
        headers=headers,
        variables=variables or {},
        response_status_code=response_status_code,
        response_headers=headers,
        response_body=response_body,
        response_media_type=response_media_type,
    )
    asyncio.run(apply_outbound_async(docs, req, runtime))
    finalize_deferred_actions(req, runtime)
    headers.clear()
    if isinstance(headers, MultiValueMap):
        for name, values in req.headers.as_dict_lists().items():
            headers.set_list(name, values)
    else:
        headers.update(dict(req.headers))


def apply_on_error(
    docs: list[PolicyDocument], req: PolicyRequest, runtime: PolicyRuntime | None = None
) -> ResponseSpec | None:
    return asyncio.run(apply_on_error_async(docs, req, runtime))
