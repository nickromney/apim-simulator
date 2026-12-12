"""The caching policies.

cache-lookup, cache-store, cache-lookup-value, cache-store-value and
cache-remove-value, with their parsers.
"""

from __future__ import annotations

import json
from collections.abc import MutableMapping
from dataclasses import dataclass, field, replace
from email.utils import formatdate, parsedate_to_datetime
from typing import Any
from xml.etree.ElementTree import Element

import httpx
from fastapi import HTTPException

from app.apim_expr import is_apim_expression
from app.policy_model import (
    MultiValueMap,
    NoOp,
    PolicyDocument,
    PolicyNode,
    PolicyRequest,
    PolicyRuntime,
    ResponseSpec,
)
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
    headers: tuple[tuple[str, str], ...]
    body: bytes
    media_type: str | None = None
    stored_at: float = 0.0
    duration: int = 0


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


@dataclass(frozen=True)
class CachedReply:
    """What a cache-lookup hit answers with, before the outbound policies after cache-store run."""

    status_code: int
    headers: tuple[tuple[str, str], ...]
    body: bytes


_HIT_VARIABLE = "_policy_response_cache_hit"
# The reply headers a cache-store replaces, whatever the backend sent (2026-12-11).
_REPLACED_HEADERS = frozenset({"cache-control", "expires"})
# A live gateway never answered from an entry stored for one second (2026-12-11).
_SHORTEST_KEPT_DURATION = 2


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


# A store is swept for expired entries once it holds this many, then again at twice what a sweep left.
_SWEEP_FLOOR = 1024
# The next sweep size per store. The stores are plain dicts on app.state, so the dict is held here with its
# mark, which keeps its id from being reused; only the latest few are kept (a forgotten store sweeps at the floor).
_SWEEP_MARKS: dict[int, tuple[dict[str, Any], int]] = {}
_SWEEP_MARKS_KEPT = 16


def _reclaim_expired(store: dict[str, Any], entry_type: type, now: float) -> None:
    """Drop the expired entries of a store that has grown, so keys never looked up again do not stay for ever.

    Only an `entry_type` entry past its own expiry goes, by the comparison and clock the lookups use; a live
    entry, a semantic-cache partition and anything of another shape stay. Sweeping at twice the size a sweep
    left keeps the cost per store constant and the store within a multiple of what is live.
    """
    held = _SWEEP_MARKS.get(id(store))
    mark = held[1] if held is not None and held[0] is store else _SWEEP_FLOOR
    if len(store) < mark:
        return
    for key in [key for key, entry in store.items() if isinstance(entry, entry_type) and entry.expires_at <= now]:
        del store[key]
    _SWEEP_MARKS.pop(id(store), None)
    _SWEEP_MARKS[id(store)] = (store, max(_SWEEP_FLOOR, 2 * len(store)))
    while len(_SWEEP_MARKS) > _SWEEP_MARKS_KEPT:
        del _SWEEP_MARKS[next(iter(_SWEEP_MARKS))]


def _vary_values(values: list[str]) -> list[str]:
    out: list[str] = []
    for item in values:
        for part in item.split(";"):
            value = part.strip()
            if value:
                out.append(value)
    return out


def _raw_query_pairs(req: PolicyRequest) -> list[tuple[str, str]]:
    """The query as the caller wrote it: names and values undecoded, a bare name an empty value."""
    raw = req.variables.get("_raw_query")
    if raw is None:
        return [(name, value) for name, values in _request_query(req).as_dict_lists().items() for value in values]
    text = raw.decode("latin-1") if isinstance(raw, bytes) else str(raw)
    pairs: list[tuple[str, str]] = []
    for segment in text.split("&"):
        if segment:
            name, _, value = segment.partition("=")
            pairs.append((name, value))
    return pairs


def _build_response_cache_key(
    req: PolicyRequest,
    *,
    vary_by_headers: list[str],
    vary_by_query_parameters: list[str],
    vary_by_developer: bool,
    vary_by_developer_groups: bool,
) -> str:
    """The entry a request reads and writes, keyed as a live gateway keyed it (2026-12-11).

    Without vary-by-query-parameter the whole query counts, its pairs sorted by
    name but the values of a repeated name kept in order; with it, only the named
    parameters, absent being a variant of its own. Names and values are compared
    as written, and header values exactly.
    """
    pairs = _raw_query_pairs(req)
    query_part: Any
    if vary_by_query_parameters:
        # `?A=1` was neither `?a=1` nor `a` absent: the name is found in any case and keyed as written.
        query_part = {
            name: [[key, value] for key, value in pairs if key.lower() == name.lower()] or None
            for name in vary_by_query_parameters
        }
    else:
        query_part = sorted(pairs, key=lambda pair: pair[0])
    headers = _request_headers(req)
    header_part = {name.lower(): headers.get_list(name) for name in vary_by_headers}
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


def _http_date(timestamp: float) -> str:
    return formatdate(int(timestamp), usegmt=True)


def downstream_cache_headers(
    mode: str, *, must_revalidate: bool, now: float, stored_at: float, duration: int
) -> dict[str, str]:
    """The caching headers a live gateway put on a cache-eligible 200, stored or served (2026-12-11).

    `none` forbids caching downstream and expires now. `private` and `public`
    allow it for what is left of the entry's time, counted in whole seconds from
    when it was stored, so `max-age` counts down on each hit.
    """
    revalidate = ["must-revalidate"] if must_revalidate else []
    if mode == "none":
        return {
            "cache-control": ", ".join(["no-store", *revalidate, "no-cache"]),
            "expires": _http_date(now),
            "pragma": "no-cache",
        }
    expires = int(stored_at) + duration
    max_age = f"max-age={max(0, expires - int(now))}"
    directives = [*revalidate, max_age, "private"] if mode == "private" else ["public", *revalidate, max_age]
    return {
        "cache-control": ", ".join(directives),
        "expires": _http_date(expires),
        "last-modified": _http_date(stored_at),
    }


def _replace_headers(target: MutableMapping[str, str], values: dict[str, str]) -> None:
    """Put the caching headers on a reply in place of any it had."""
    replaced = _REPLACED_HEADERS | set(values)
    for name in [name for name in target if name.lower() in replaced]:
        del target[name]
    for name, value in values.items():
        target[name] = value


def _header_pairs(headers: Any) -> tuple[tuple[str, str], ...]:
    """Every header, a repeated one once per value, without those a cache-store replaces."""
    pairs = headers.as_pairs() if isinstance(headers, MultiValueMap) else list(headers.items())
    return tuple((name, str(value)) for name, value in pairs if name.lower() not in _REPLACED_HEADERS)


def _entry_header(entry: ResponseCacheEntry, name: str) -> str | None:
    return next((value for key, value in entry.headers if key.lower() == name), None)


def _etag_matches(condition: str, etag: str | None) -> bool:
    tags = [item.strip() for item in condition.split(",")]
    return "*" in tags or (etag is not None and etag in tags)


def _not_modified(req: PolicyRequest, entry: ResponseCacheEntry) -> bool:
    """Whether a conditional request is answered 304 from the entry, as a live gateway answered it (2026-12-11)."""
    headers = _request_headers(req)
    if_none_match = headers.get("if-none-match")
    if if_none_match is not None:
        return _etag_matches(if_none_match, _entry_header(entry, "etag"))
    since = _parsed_http_date(headers.get("if-modified-since"))
    if since is None:
        return False
    modified = _parsed_http_date(_entry_header(entry, "last-modified"))
    return (modified if modified is not None else entry.stored_at) <= since


def _parsed_http_date(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return parsedate_to_datetime(value).timestamp()
    except (TypeError, ValueError, IndexError):
        return None


def _cached_reply(
    req: PolicyRequest, entry: ResponseCacheEntry, context: ResponseCachePolicyContext, now: float
) -> CachedReply:
    caching = downstream_cache_headers(
        context.downstream_caching_type,
        must_revalidate=context.must_revalidate,
        now=now,
        stored_at=entry.stored_at,
        duration=entry.duration,
    )
    if _not_modified(req, entry):
        etag = _entry_header(entry, "etag")
        kept = (("etag", etag),) if etag is not None else ()
        return CachedReply(304, kept + tuple(caching.items()), b"")
    kept = tuple((name, value) for name, value in entry.headers if name.lower() not in caching)
    return CachedReply(entry.status_code, kept + tuple(caching.items()), entry.body)


def cache_hit_reply(req: PolicyRequest) -> httpx.Response | None:
    """The reply a cache-lookup hit in inbound left for the outbound policies after cache-store, or None."""
    reply = req.variables.get(_HIT_VARIABLE)
    if not isinstance(reply, CachedReply):
        return None
    response = httpx.Response(reply.status_code, content=reply.body)
    # Set after the body so a stored Content-Encoding is replayed, not decoded.
    response.headers = httpx.Headers(_joined(reply.headers))
    return response


def _joined(pairs: tuple[tuple[str, str], ...]) -> list[tuple[str, str]]:
    """A repeated header as one line, its values joined by a bare comma as a live gateway replayed it (2026-12-11)."""
    joined: dict[str, tuple[str, list[str]]] = {}
    out: list[tuple[str, str]] = []
    for name, value in pairs:
        if name.lower() == "set-cookie":
            out.append((name, value))
        else:
            joined.setdefault(name.lower(), (name, []))[1].append(value)
    return [(name, ",".join(values)) for name, values in joined.values()] + out


def outbound_after_cache_store(docs: list[PolicyDocument]) -> list[PolicyDocument]:
    """The documents with only the outbound policies after cache-store left, each in its own scope.

    On a hit a live gateway kept what outbound set before cache-store, as it
    was stored, and ran what follows it again (2026-12-11).
    """
    from app.policy import _effective_section_steps
    from app.policy_flow import _iter_policy_nodes

    steps = _effective_section_steps(docs, "outbound")
    store = next(
        (
            index
            for index, (_scope, step) in enumerate(steps)
            if any(isinstance(node, CacheStore) for node in _iter_policy_nodes([step]))
        ),
        len(steps),
    )
    emptied = [replace(doc, outbound=[], sections_present=doc.sections_present | {"outbound"}) for doc in docs]
    runs: list[PolicyDocument] = []
    for scope, step in steps[store + 1 :]:
        if runs and runs[-1].scope == scope:
            runs[-1].outbound.append(step)
            continue
        runs.append(
            PolicyDocument(
                inbound=[],
                backend=[],
                outbound=[NoOp(), step],
                on_error=[],
                sections_present=frozenset({"outbound"}),
                named_values_resolved=all(doc.named_values_resolved for doc in docs),
                scope=scope,
            )
        )
    return emptied + runs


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
        req.variables["_policy_response_cache_active"] = True
        context = self._context(req, runtime)
        if context is None:
            return None
        req.variables["_policy_response_cache_context"] = context
        req.variables["_log_cache"] = "miss"
        now = _policy_now(runtime)
        entry = runtime.response_cache.get(context.cache_key)
        if isinstance(entry, ResponseCacheEntry) and entry.expires_at <= now:
            runtime.response_cache.pop(context.cache_key, None)
        elif isinstance(entry, ResponseCacheEntry):
            reply = _cached_reply(req, entry, context, now)
            req.variables[_HIT_VARIABLE] = reply
            req.variables["_log_cache"] = "hit"
            _record_step(runtime, "cache-lookup", {"status": "hit", "cache_key": context.cache_key})
            return ResponseSpec(status_code=reply.status_code, headers=dict(reply.headers), body=reply.body)
        _record_step(runtime, "cache-lookup", {"status": "miss", "cache_key": context.cache_key})
        return None

    def _context(self, req: PolicyRequest, runtime: PolicyRuntime) -> ResponseCachePolicyContext | None:
        """How this request is cached, or None when it is neither looked up nor stored."""
        skipped = self._skip_reason(req, runtime)
        if skipped is not None:
            _record_step(runtime, "cache-lookup", {"status": "skipped", "reason": skipped})
            return None
        cache_key = _build_response_cache_key(
            req,
            vary_by_headers=[item.lower() for item in self.vary_by_headers],
            vary_by_query_parameters=self.vary_by_query_parameters,
            vary_by_developer=_policy_bool(self.vary_by_developer, req, runtime, default=False),
            vary_by_developer_groups=_policy_bool(self.vary_by_developer_groups, req, runtime, default=False),
        )
        return ResponseCachePolicyContext(
            cache_key=cache_key,
            downstream_caching_type=_normalize_downstream_caching_type(
                render_policy_value(self.downstream_caching_type or "none", req, runtime)
            ),
            must_revalidate=_policy_bool(self.must_revalidate, req, runtime, default=True),
            allow_private_response_caching=_policy_bool(self.allow_private_response_caching, req, runtime),
        )

    def _skip_reason(self, req: PolicyRequest, runtime: PolicyRuntime) -> str | None:
        # A live gateway with no external cache answered caching-type="external"
        # uncached, with no caching headers and no error (2026-12-11).
        if (self.caching_type or "").strip().lower() == "external":
            return "no_external_cache"
        if req.method.upper() != "GET":
            return "method_not_get"
        allow_private = _policy_bool(self.allow_private_response_caching, req, runtime, default=False)
        if _request_headers(req).get("authorization") and not allow_private:
            return "private_response_caching_disabled"
        return None


@dataclass(frozen=True)
class CacheStore(PolicyNode):
    duration: str
    cache_response: str | None = None

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        if runtime is None or isinstance(req.variables.get(_HIT_VARIABLE), CachedReply):
            return None
        context = req.variables.get("_policy_response_cache_context")
        if not isinstance(context, ResponseCachePolicyContext):
            return None
        # Learn: without cache-response only a 200 is stored, as a live gateway did (2026-12-11).
        if not (
            _policy_bool(self.cache_response, req, runtime)
            if self.cache_response is not None
            else req.response_status_code == 200
        ):
            _record_step(runtime, "cache-store", {"status": "skipped", "reason": "response_not_cacheable"})
            return None
        ttl = max(0, _policy_int(self.duration, req, runtime, default=0))
        now = _policy_now(runtime)
        target = _response_header_target(req)
        if ttl >= _SHORTEST_KEPT_DURATION:
            runtime.response_cache[context.cache_key] = ResponseCacheEntry(
                expires_at=now + ttl,
                status_code=req.response_status_code or 200,
                headers=_header_pairs(target),
                body=req.response_body,
                media_type=req.response_media_type,
                stored_at=now,
                duration=ttl,
            )
            _reclaim_expired(runtime.response_cache, ResponseCacheEntry, now)
        caching = downstream_cache_headers(
            context.downstream_caching_type,
            must_revalidate=context.must_revalidate,
            now=now,
            stored_at=now,
            duration=ttl,
        )
        _replace_headers(target, caching)
        status = "stored" if ttl >= _SHORTEST_KEPT_DURATION else "not_kept"
        _record_step(runtime, "cache-store", {"status": status, "cache_key": context.cache_key, "ttl_seconds": ttl})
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
        # A live gateway keeps answering "miss" for a key this request already missed, even after the request
        # stores it, until the request next waits for something (2026-12-11). A store with no miss before it
        # is seen at once, and the next request sees the stored value either way.
        missed = key in runtime.missed_cache_keys
        entry = None if missed else _cleanup_value_cache(runtime.value_cache, key, now)
        if entry is not None:
            req.variables[self.variable_name] = entry.value
            _record_variable_write(runtime, self.variable_name, entry.value, "cache-lookup-value")
            _record_step(runtime, "cache-lookup-value", {"status": "hit", "cache_key": key, "adapted": adapted})
            return None
        runtime.missed_cache_keys.add(key)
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
        now = _policy_now(runtime)
        runtime.value_cache[key] = ValueCacheEntry(expires_at=now + ttl, value=value)
        _reclaim_expired(runtime.value_cache, ValueCacheEntry, now)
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


_INT32_MAX = 2147483647
_LOOKUP_ATTRIBUTES = frozenset(
    {
        "vary-by-developer",
        "vary-by-developer-groups",
        "downstream-caching-type",
        "must-revalidate",
        "allow-private-response-caching",
        "caching-type",
    }
)
_STORE_ATTRIBUTES = frozenset({"duration", "cache-response"})
_LOOKUP_ENUMS = (
    ("caching-type", frozenset({"internal", "external", "prefer-external"})),
    ("downstream-caching-type", frozenset({"none", "private", "public"})),
)


def _cache_refusal(el: Element, reason: str) -> HTTPException:
    """Azure's save-time refusal wording (2026-12-11), without the line and column the parser cannot know."""
    return HTTPException(status_code=500, detail=f"Error in element '{el.tag}': {reason}")


def _out_of_range(el: Element, name: str) -> HTTPException:
    value = el.attrib.get(name, "")
    return _cache_refusal(
        el, f"The '{name}' attribute is invalid - The value '{value}' is not within allowed values range."
    )


def _check_declared(el: Element, declared: frozenset[str], required: tuple[str, ...]) -> None:
    for name in required:
        if name not in el.attrib:
            raise _cache_refusal(el, f"The required attribute '{name}' is missing.")
    for name in el.attrib:
        if name not in declared:
            raise _cache_refusal(el, f"The '{name}' attribute is not declared.")


def _check_bool(el: Element, name: str) -> None:
    value = el.attrib.get(name)
    if value is None or is_apim_expression(value) or value.strip().lower() in {"true", "false"}:
        return
    raise _out_of_range(el, name)


def _parse_cache_lookup(el: Element) -> CacheLookup:
    _check_declared(el, _LOOKUP_ATTRIBUTES, ("vary-by-developer", "vary-by-developer-groups"))
    for name in ("vary-by-developer", "vary-by-developer-groups", "allow-private-response-caching"):
        _check_bool(el, name)
    for name, allowed in _LOOKUP_ENUMS:
        value = el.attrib.get(name)
        if value is not None and not is_apim_expression(value) and value.strip().lower() not in allowed:
            raise _out_of_range(el, name)
    if any(not _text_or_empty(item) for item in el.findall("vary-by-header")):
        raise _cache_refusal(el, "header name cannot be empty.")
    return CacheLookup(
        vary_by_headers=_vary_values([_text_or_empty(item) for item in el.findall("vary-by-header")]),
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


def _check_duration(el: Element) -> None:
    duration = el.attrib["duration"].strip()
    if is_apim_expression(duration):
        return
    try:
        seconds = int(duration)
    except ValueError:
        raise _out_of_range(el, "duration") from None
    if seconds > _INT32_MAX or seconds < -_INT32_MAX - 1:
        raise _out_of_range(el, "duration")
    if seconds < 1:
        raise _cache_refusal(el, f"The field duration must be between 1 and {_INT32_MAX}.")


def _parse_cache_store(el: Element) -> CacheStore:
    _check_declared(el, _STORE_ATTRIBUTES, ("duration",))
    _check_duration(el)
    _check_bool(el, "cache-response")
    return CacheStore(duration=el.attrib["duration"].strip(), cache_response=el.attrib.get("cache-response"))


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
