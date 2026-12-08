"""The caching policies.

cache-lookup, cache-store, cache-lookup-value, cache-store-value and
cache-remove-value, with their parsers.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any
from xml.etree.ElementTree import Element

from fastapi import HTTPException

from app.apim_expr import is_apim_expression
from app.policy_model import PolicyNode, PolicyRequest, PolicyRuntime, ResponseSpec
from app.policy_values import (
    _policy_bool,
    _policy_int,
    _policy_now,
    _record_step,
    _record_variable_write,
    _request_headers,
    _request_query,
    _response_header_target,
    _text_or_empty,
    evaluate_policy_value,
    render_policy_value,
)


@dataclass(frozen=True)
class ResponseCacheEntry:
    expires_at: float
    status_code: int
    headers: dict[str, str]
    body: bytes
    media_type: str | None = None


@dataclass(frozen=True)
class ValueCacheEntry:
    expires_at: float
    value: Any


@dataclass(frozen=True)
class ResponseCachePolicyContext:
    cache_key: str
    downstream_caching_type: str
    must_revalidate: bool
    allow_private_response_caching: bool


def _normalize_cache_caching_type(caching_type: str | None) -> tuple[str, bool]:
    normalized = (caching_type or "prefer-external").strip().lower() or "prefer-external"
    if normalized == "external":
        raise HTTPException(status_code=500, detail="Unsupported caching-type external")
    if normalized not in {"internal", "prefer-external"}:
        raise HTTPException(status_code=500, detail=f"Unsupported caching-type {normalized}")
    if normalized == "prefer-external":
        return "internal", True
    return "internal", False


def _normalize_downstream_caching_type(caching_type: str | None) -> str:
    mode = (caching_type or "none").strip().lower() or "none"
    if mode not in {"none", "private", "public"}:
        raise HTTPException(status_code=500, detail=f"Unsupported downstream-caching-type {mode}")
    return mode


def _validate_cache_enum(value: str | None, *, name: str, allowed: set[str], allow_expression: bool = False) -> None:
    # Learn documents the allowed values but not the gateway's validation
    # status/message; the simulator keeps its policy-configuration 500 shape.
    if value is None or not value.strip():
        return
    normalized = value.strip().lower()
    if allow_expression and is_apim_expression(value):
        return
    if normalized in allowed:
        return
    raise HTTPException(status_code=500, detail=f"Unsupported {name} {normalized}")


def _cleanup_value_cache(store: dict[str, Any], key: str, now: float) -> ValueCacheEntry | None:
    entry = store.get(key)
    if not isinstance(entry, ValueCacheEntry):
        return None
    if entry.expires_at <= now:
        store.pop(key, None)
        return None
    return entry


def _vary_values(values: list[str]) -> list[str]:
    out: list[str] = []
    for item in values:
        for part in item.split(";"):
            value = part.strip()
            if value:
                out.append(value)
    return out


def _build_response_cache_key(
    req: PolicyRequest,
    *,
    vary_by_headers: list[str],
    vary_by_query_parameters: list[str],
    vary_by_developer: bool,
    vary_by_developer_groups: bool,
) -> str:
    request_headers = _request_headers(req)
    request_query = _request_query(req)
    query_names = vary_by_query_parameters or sorted(request_query.keys())
    query_part = {name: request_query.get(name, "") for name in query_names}
    header_part = {name.lower(): request_headers.get(name.lower(), "") for name in vary_by_headers}
    developer = str(req.variables.get("subscription_owner") or "anonymous") if vary_by_developer else ""
    groups = req.variables.get("subscription_groups")
    group_part = sorted(str(item) for item in groups) if vary_by_developer_groups and isinstance(groups, list) else []
    return json.dumps(
        {
            "route": str(req.variables.get("route") or ""),
            "method": req.method.upper(),
            "path": req.path,
            "query": query_part,
            "headers": header_part,
            "developer": developer,
            "groups": group_part,
        },
        sort_keys=True,
        separators=(",", ":"),
    )


def _apply_downstream_cache_headers(
    headers: dict[str, str],
    *,
    downstream_caching_type: str,
    must_revalidate: bool,
) -> None:
    # Learn defines the modes and must-revalidate directive, but not the
    # exact serialized Cache-Control value; retain the local header contract.
    mode = _normalize_downstream_caching_type(downstream_caching_type)
    if mode == "none":
        headers["cache-control"] = "no-store"
        return
    directives = [mode]
    if must_revalidate:
        directives.append("must-revalidate")
    headers["cache-control"] = ", ".join(directives)


@dataclass(frozen=True)
class CacheLookup(PolicyNode):
    vary_by_headers: list[str] = field(default_factory=list)
    vary_by_query_parameters: list[str] = field(default_factory=list)
    vary_by_developer: str = "false"
    vary_by_developer_groups: str = "false"
    downstream_caching_type: str = "none"
    must_revalidate: str = "true"
    allow_private_response_caching: str = "false"
    caching_type: str = "prefer-external"

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        if runtime is None:
            return None
        _, adapted = _normalize_cache_caching_type(self.caching_type)
        req.variables["_policy_response_cache_active"] = True
        # Learn specifies GET-only lookup but is silent on GET request bodies;
        # the local adaptation checks the method and does not add body filtering.
        if req.method.upper() != "GET":
            _record_step(runtime, "cache-lookup", {"status": "skipped", "reason": "method_not_get"})
            return None
        allow_private = _policy_bool(self.allow_private_response_caching, req, runtime, default=False)
        request_headers = _request_headers(req)
        if request_headers.get("authorization") and not allow_private:
            _record_step(runtime, "cache-lookup", {"status": "skipped", "reason": "private_response_caching_disabled"})
            return None
        vary_by_developer = _policy_bool(self.vary_by_developer, req, runtime, default=False)
        vary_by_developer_groups = _policy_bool(self.vary_by_developer_groups, req, runtime, default=False)
        downstream_caching_type = _normalize_downstream_caching_type(
            render_policy_value(self.downstream_caching_type or "none", req, runtime)
        )
        must_revalidate = _policy_bool(self.must_revalidate, req, runtime, default=True)
        cache_key = _build_response_cache_key(
            req,
            vary_by_headers=[item.lower() for item in self.vary_by_headers],
            vary_by_query_parameters=self.vary_by_query_parameters,
            vary_by_developer=vary_by_developer,
            vary_by_developer_groups=vary_by_developer_groups,
        )
        req.variables["_policy_response_cache_context"] = ResponseCachePolicyContext(
            cache_key=cache_key,
            downstream_caching_type=downstream_caching_type,
            must_revalidate=must_revalidate,
            allow_private_response_caching=allow_private,
        )
        req.variables["_log_cache"] = "miss"
        entry = runtime.response_cache.get(cache_key)
        if isinstance(entry, ResponseCacheEntry):
            if entry.expires_at <= _policy_now(runtime):
                runtime.response_cache.pop(cache_key, None)
            else:
                headers = dict(entry.headers)
                _apply_downstream_cache_headers(
                    headers,
                    downstream_caching_type=downstream_caching_type,
                    must_revalidate=must_revalidate,
                )
                req.variables["_log_cache"] = "hit"
                _record_step(runtime, "cache-lookup", {"status": "hit", "adapted": adapted, "cache_key": cache_key})
                return ResponseSpec(
                    status_code=entry.status_code,
                    headers=headers,
                    body=entry.body,
                    media_type=entry.media_type,
                )
        _record_step(runtime, "cache-lookup", {"status": "miss", "adapted": adapted, "cache_key": cache_key})
        return None


@dataclass(frozen=True)
class CacheStore(PolicyNode):
    duration: str
    cache_response: str | None = None

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        if runtime is None:
            return None
        context = req.variables.get("_policy_response_cache_context")
        if not isinstance(context, ResponseCachePolicyContext):
            return None
        if req.method.upper() != "GET":
            _record_step(runtime, "cache-store", {"status": "skipped", "reason": "method_not_get"})
            return None
        should_store = (
            _policy_bool(self.cache_response, req, runtime, default=False)
            if self.cache_response is not None
            else req.response_status_code == 200
        )
        if not should_store:
            _record_step(runtime, "cache-store", {"status": "skipped", "reason": "response_not_cacheable"})
            return None
        ttl = max(0, _policy_int(self.duration, req, runtime, default=0))
        if ttl <= 0:
            _record_step(runtime, "cache-store", {"status": "skipped", "reason": "non_positive_ttl"})
            return None
        headers = dict(_response_header_target(req))
        _apply_downstream_cache_headers(
            headers,
            downstream_caching_type=context.downstream_caching_type,
            must_revalidate=context.must_revalidate,
        )
        runtime.response_cache[context.cache_key] = ResponseCacheEntry(
            expires_at=_policy_now(runtime) + ttl,
            status_code=req.response_status_code or 200,
            headers=headers,
            body=req.response_body,
            media_type=req.response_media_type,
        )
        _record_step(runtime, "cache-store", {"status": "stored", "cache_key": context.cache_key, "ttl_seconds": ttl})
        return None


@dataclass(frozen=True)
class CacheLookupValue(PolicyNode):
    key: str
    variable_name: str
    default_value: str | None = None
    caching_type: str = "prefer-external"

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        if runtime is None:
            return None
        _, adapted = _normalize_cache_caching_type(self.caching_type)
        key = render_policy_value(self.key, req, runtime)
        now = _policy_now(runtime)
        entry = _cleanup_value_cache(runtime.value_cache, key, now)
        if entry is not None:
            req.variables[self.variable_name] = entry.value
            _record_variable_write(runtime, self.variable_name, entry.value, "cache-lookup-value")
            _record_step(runtime, "cache-lookup-value", {"status": "hit", "cache_key": key, "adapted": adapted})
            return None
        if self.default_value is not None:
            value = evaluate_policy_value(self.default_value, req, runtime)
            req.variables[self.variable_name] = value
            _record_variable_write(runtime, self.variable_name, value, "cache-lookup-value-default")
        _record_step(runtime, "cache-lookup-value", {"status": "miss", "cache_key": key, "adapted": adapted})
        return None


@dataclass(frozen=True)
class CacheStoreValue(PolicyNode):
    key: str
    value: str
    duration: str
    caching_type: str = "prefer-external"

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        if runtime is None:
            return None
        _, adapted = _normalize_cache_caching_type(self.caching_type)
        key = render_policy_value(self.key, req, runtime)
        value = evaluate_policy_value(self.value, req, runtime)
        ttl = max(0, _policy_int(self.duration, req, runtime, default=0))
        # APIM stores this value asynchronously; the local in-memory adaptation
        # writes it synchronously and deliberately does not emulate latency.
        runtime.value_cache[key] = ValueCacheEntry(expires_at=_policy_now(runtime) + ttl, value=value)
        _record_step(
            runtime, "cache-store-value", {"status": "stored", "cache_key": key, "ttl_seconds": ttl, "adapted": adapted}
        )
        return None


@dataclass(frozen=True)
class CacheRemoveValue(PolicyNode):
    key: str
    caching_type: str = "prefer-external"
    fail_on_cache_removal_error: str = "false"

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        if runtime is None:
            return None
        _, adapted = _normalize_cache_caching_type(self.caching_type)
        key = render_policy_value(self.key, req, runtime)
        fail_on_error = _policy_bool(self.fail_on_cache_removal_error, req, runtime, default=False)
        try:
            removed = runtime.value_cache.pop(key, None) is not None
        except Exception:
            # The local dictionary has no removal failure path in normal use.
            if fail_on_error:
                raise
            _record_step(
                runtime,
                "cache-remove-value",
                {"status": "ignored-removal-error", "cache_key": key, "adapted": adapted},
            )
            return None
        _record_step(
            runtime,
            "cache-remove-value",
            {"status": "removed" if removed else "miss", "cache_key": key, "adapted": adapted},
        )
        return None


def _parse_cache_lookup(el: Element) -> CacheLookup:
    for attribute in ("vary-by-developer", "vary-by-developer-groups"):
        if attribute not in el.attrib:
            # Learn marks both attributes required but does not define the
            # policy-configuration error status/message.
            raise HTTPException(status_code=500, detail=f"cache-lookup requires {attribute}")
    _validate_cache_enum(
        el.attrib.get("caching-type"),
        name="caching-type",
        allowed={"internal", "external", "prefer-external"},
    )
    _validate_cache_enum(
        el.attrib.get("downstream-caching-type"),
        name="downstream-caching-type",
        allowed={"none", "private", "public"},
        allow_expression=True,
    )
    return CacheLookup(
        vary_by_headers=_vary_values(
            [_text_or_empty(item) for item in el.findall("vary-by-header") if _text_or_empty(item)]
        ),
        vary_by_query_parameters=_vary_values(
            [_text_or_empty(item) for item in el.findall("vary-by-query-parameter") if _text_or_empty(item)]
        ),
        vary_by_developer=str(el.attrib.get("vary-by-developer") or "false"),
        vary_by_developer_groups=str(el.attrib.get("vary-by-developer-groups") or "false"),
        downstream_caching_type=str(el.attrib.get("downstream-caching-type") or "none"),
        must_revalidate=str(el.attrib.get("must-revalidate") or "true"),
        allow_private_response_caching=str(el.attrib.get("allow-private-response-caching") or "false"),
        caching_type=str(el.attrib.get("caching-type") or "prefer-external"),
    )


def _parse_cache_store(el: Element) -> CacheStore:
    duration = (el.attrib.get("duration") or "").strip()
    if not duration:
        raise HTTPException(status_code=500, detail="cache-store requires duration")
    return CacheStore(duration=duration, cache_response=el.attrib.get("cache-response"))


def _parse_cache_lookup_value(el: Element) -> CacheLookupValue:
    key = (el.attrib.get("key") or "").strip()
    variable_name = (el.attrib.get("variable-name") or "").strip()
    if not key:
        raise HTTPException(status_code=500, detail="cache-lookup-value requires key")
    if not variable_name:
        raise HTTPException(status_code=500, detail="cache-lookup-value requires variable-name")
    _validate_cache_enum(
        el.attrib.get("caching-type"),
        name="caching-type",
        allowed={"internal", "external", "prefer-external"},
    )
    return CacheLookupValue(
        key=key,
        variable_name=variable_name,
        default_value=el.attrib.get("default-value"),
        caching_type=str(el.attrib.get("caching-type") or "prefer-external"),
    )


def _parse_cache_store_value(el: Element) -> CacheStoreValue:
    key = (el.attrib.get("key") or "").strip()
    value = (el.attrib.get("value") or "").strip()
    duration = (el.attrib.get("duration") or "").strip()
    if not key:
        raise HTTPException(status_code=500, detail="cache-store-value requires key")
    if value == "":
        raise HTTPException(status_code=500, detail="cache-store-value requires value")
    if not duration:
        raise HTTPException(status_code=500, detail="cache-store-value requires duration")
    _validate_cache_enum(
        el.attrib.get("caching-type"),
        name="caching-type",
        allowed={"internal", "external", "prefer-external"},
    )
    return CacheStoreValue(
        key=key,
        value=value,
        duration=duration,
        caching_type=str(el.attrib.get("caching-type") or "prefer-external"),
    )


def _parse_cache_remove_value(el: Element) -> CacheRemoveValue:
    key = (el.attrib.get("key") or "").strip()
    if not key:
        raise HTTPException(status_code=500, detail="cache-remove-value requires key")
    _validate_cache_enum(
        el.attrib.get("caching-type"),
        name="caching-type",
        allowed={"internal", "external", "prefer-external"},
    )
    return CacheRemoveValue(
        key=key,
        caching_type=str(el.attrib.get("caching-type") or "prefer-external"),
        fail_on_cache_removal_error=str(el.attrib.get("fail-on-cache-removal-error") or "false"),
    )
