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
import functools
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
from app.policy_callouts import (
    ForwardRequest,
    SendRequest,
    SetBackendService,
    _parse_forward_request,
    _parse_send_request,
    _parse_set_backend_service,
    _required_send_request_child,
    _validate_send_request_shape,
)
from app.policy_catalogue import CATALOGUE, policy_element
from app.policy_errors import PolicyConnectionError, element_name
from app.policy_expr_types import element_type_error
from app.policy_flow import (
    _RETRY_MAX_COUNT,
    Choose,
    LimitConcurrency,
    Retry,
    Wait,
    _apply_steps_async,
    _iter_policy_nodes,
    _retry_seconds,
    _set_policy_execution_context,
    retry_sleep,
)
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
from app.policy_parser import (
    _CONSTANT_ELEMENTS,
    _ELEMENT_PARSERS,
    _expand_inspection_fragments,
    _extension_parsers,
    _fragment_elements,
    _parse_children,
    _parse_choose,
    _parse_extension,
    _parse_included_fragment,
    _parse_node,
    _parse_retry,
    _parse_retry_condition,
    _refuse_bad_attributes,
    _resolve_policy_fragment_named_values,
    _resolve_policy_tree_named_values,
    _retry_wraps_forward,
    _validate_section_structure,
    expand_policy_fragments_xml,
    parse_policies_xml,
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


async def apply_preflight(
    docs: list[PolicyDocument], req: PolicyRequest, runtime: PolicyRuntime | None = None
) -> ResponseSpec | None:
    """Answer a CORS preflight from the in-scope `cors` policies.

    Returns None when no `cors` policy is in scope, or none matched and none
    terminates (the caller then treats the request as an ordinary OPTIONS). Only cors is evaluated; the other policies
    run on the approved request.
    """
    origin = _header_ci(req.headers, "origin") or ""
    policies = [step for _, step in _effective_section_steps(docs, "inbound") if isinstance(step, Cors)]
    for policy in policies:
        if policy.matches_preflight(origin, req, runtime):
            return ResponseSpec(status_code=200, headers=policy.preflight_headers(origin, req, runtime))
        if policy._terminates_unmatched(req, runtime):
            return ResponseSpec(status_code=200, headers={})
    return None


def apply_cors_before_key_check(
    docs: list[PolicyDocument], req: PolicyRequest, runtime: PolicyRuntime | None = None
) -> ResponseSpec | None:
    """Apply the `cors` policies at the top of the inbound section to a request whose key is refused.

    A live gateway applied them before it checked the key, wherever they stood in the section, and
    left one inside a `choose` alone (tests/test_live_cors_refusal.py, 2026-12-16). The headers are
    queued on `req`; a reply is returned when an unmatched origin ends the request.
    """
    for _, step in _effective_section_steps(docs, "inbound"):
        answer = step.apply(req, runtime) if isinstance(step, Cors) else None
        if answer is not None:
            return answer
    return None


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


# Outbound steps that work on a reply still arriving, unless an expression in one reads the body.
# A live gateway passed the reply on part by part around them (2026-12-15); any other step has the
# body read first, so a new policy that changes it cannot be handed an empty one.
@functools.cache
def _body_free_steps() -> tuple[type[PolicyNode], ...]:
    from app.diagnostic_logging import Trace
    from app.policy_transforms import SetStatus

    return (
        NoOp,
        SetHeader,
        SetStatus,
        SetVariable,
        Cors,
        Trace,
        EmitMetric,
        CacheStoreValue,
        CacheLookupValue,
        CacheRemoveValue,
    )


_REQUEST_BODY = re.compile(r"\bRequest\s*\.\s*Body\b")
_ANY_BODY = re.compile(r"\.\s*Body\b|HttpMessage")


def _expressions_read_response_body(value: object) -> bool:
    """Whether any expression in a step may read a body other than the request's.

    Judged on the text, so it can only err by reading a body that was not needed.
    """
    return _ANY_BODY.search(_REQUEST_BODY.sub("", repr(value))) is not None


def _reads_response_body(step: PolicyNode) -> bool:
    known = step.__dict__.get("_reads_response_body")
    if known is None:
        if isinstance(step, Choose):
            nested = [item for _cond, steps in step.branches for item in steps] + list(step.otherwise)
            known = any(_expressions_read_response_body(condition) for condition, _steps in step.branches)
        else:
            nested = list(step.steps) if isinstance(step, Retry | LimitConcurrency | Wait) else []
            known = not (nested or isinstance(step, _body_free_steps())) or _expressions_read_response_body(step)
        known = known or any(_reads_response_body(item) for item in nested)
        object.__setattr__(step, "_reads_response_body", known)  # nodes are parsed once and shared by requests
    return known


def outbound_reads_response_body(docs: list[PolicyDocument], runtime: PolicyRuntime | None = None) -> bool:
    """Whether anything still to run needs the response body in memory.

    Streaming leaves the body unread, so set-body and validate-content would see
    nothing unless the gateway buffers first.
    """
    return (
        any(_reads_response_body(step) for _scope, step in _effective_section_steps(docs, "outbound"))
        # on-error can follow a failing outbound policy; there only an expression can want the backend's body.
        or any(_expressions_read_response_body(step) for _scope, step in _effective_section_steps(docs, "on_error"))
        # After the reply a throttle evaluates its increment-condition, and a bandwidth quota counts the body.
        or any(
            getattr(action, "bandwidth", None) is not None or _expressions_read_response_body(action)
            for action in (runtime.deferred_actions if runtime else ())
        )
    )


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
            req.policy_variables[name] = value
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
    if runtime is not None:
        for action in runtime.deferred_actions:
            action.on_backend_response(req, runtime)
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
    policy_variables: dict[str, Any] | None = None,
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
        policy_variables=policy_variables,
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
