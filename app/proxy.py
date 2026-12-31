from __future__ import annotations

import heapq
import operator
import re
import threading
from collections.abc import Iterable, MutableMapping, Sequence
from dataclasses import dataclass, field
from fnmatch import fnmatch
from typing import Any

from fastapi import Request

from app.config import (
    MANAGED_GATEWAY_ID,
    ApiConfig,
    ApiVersioningScheme,
    GatewayConfig,
    RouteConfig,
    RouteMatch,
    _path_segments,
    _template_parameter,
    _template_parts,
    route_index_generation,
)
from app.security import AuthContext, build_client_principal
from app.workspaces import route_served_on_gateway

HOP_BY_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
    "host",
}

INTERNAL_UPSTREAM_HEADERS = {
    "x-apim-user-object-id",
    "x-apim-user-email",
    "x-apim-user-name",
    "x-apim-auth-method",
    "x-apim-products",
    "x-apim-backend-id",
    "x-apim-managed-identity",
    "x-apim-managed-identity-resource",
    "x-apim-client-certificate",
    "x-apim-client-certificate-thumbprints",
    "x-user-id",
    "x-user-name",
    "x-ms-client-principal",
    "x-ms-client-principal-name",
}


@dataclass(frozen=True)
class ResolvedRoute:
    route: RouteConfig
    upstream_path: str
    api_version: str | None = None
    matched_parameters: dict[str, str] = field(default_factory=dict)
    matched_query_parameters: frozenset[str] = frozenset()
    gateway_id: str = MANAGED_GATEWAY_ID


def _normalize_host(host: str) -> str:
    normalized = host.strip().lower()
    if not normalized:
        return ""
    # Prefer the first proxy hop host if a list is forwarded.
    return normalized.split(",", 1)[0].strip()


def _strip_port(host: str) -> str:
    if not host:
        return ""
    # Bracketed IPv6, optionally with port.
    if host.startswith("["):
        end = host.find("]")
        if end != -1:
            return host[: end + 1]
        return host
    if ":" in host:
        left, right = host.rsplit(":", 1)
        if right.isdigit():
            return left
    return host


def _expand_host_candidates(raw_host: str) -> list[str]:
    normalized = _normalize_host(raw_host)
    if not normalized:
        return []

    candidates: list[str] = []
    for value in (normalized, _strip_port(normalized)):
        if value and value not in candidates:
            candidates.append(value)
    return candidates


def _request_host_candidate_groups(request: Request) -> list[list[str]]:
    groups: list[list[str]] = []
    raw_values = [
        request.headers.get("x-forwarded-host", ""),
        request.headers.get("host", ""),
        request.url.hostname or "",
    ]
    for raw in raw_values:
        candidates = _expand_host_candidates(raw)
        if not candidates:
            continue
        if candidates in groups:
            continue
        groups.append(candidates)
    return groups


def _host_pattern_matches(pattern: str, request_host: str) -> bool:
    """Does one host_match entry match one request host?

    Both sides are compared with and without their port, because a route may be
    written as `api.example.com` while the Host header carries `api.example.com:8443`,
    or the other way round. A pattern containing `*` is matched as a glob.
    """
    request_no_port = _strip_port(request_host)
    for candidate in (pattern, _strip_port(pattern)):
        if candidate in (request_host, request_no_port):
            return True
        if "*" in candidate and (fnmatch(request_host, candidate) or fnmatch(request_no_port, candidate)):
            return True
    return False


def _route_matches_host(route: RouteConfig, request_hosts: list[str]) -> bool:
    """A route with no host_match answers for any host; one with it needs a hit."""
    if not route.host_match:
        return True
    if not request_hosts:
        return False
    patterns = [normalized for expected in route.host_match if (normalized := _normalize_host(expected))]
    return any(_host_pattern_matches(pattern, request_host) for pattern in patterns for request_host in request_hosts)


def gateway_for_hosts(config: GatewayConfig, request_hosts: list[str]) -> str:
    """The workspace gateway whose host name the request used, else the managed gateway."""
    for gateway_id, gateway in config.workspace_gateways.items():
        patterns = [
            normalized for host in gateway.effective_host_names(gateway_id) if (normalized := _normalize_host(host))
        ]
        if any(_host_pattern_matches(pattern, host) for pattern in patterns for host in request_hosts):
            return gateway_id
    return MANAGED_GATEWAY_ID


def _route_on_gateway(config: GatewayConfig, route: RouteConfig, gateway_id: str) -> bool:
    return route_served_on_gateway(config, route, gateway_id)


_IndexedRoute = tuple[int, RouteConfig]
_DECLARATION_ORDER = operator.itemgetter(0)


@dataclass(frozen=True)
class _VersionBucket:
    """One version's routes, sub-indexed by the first literal operation segment."""

    by_segment: dict[tuple[int, str], list[_IndexedRoute]]
    depths: tuple[int, ...]
    rest: list[_IndexedRoute]

    def candidates(self, upstream_path: str) -> Iterable[RouteConfig]:
        # A route filed under (depth, literal) can only match a path whose
        # segment at that depth casefolds to the literal (_match_segments);
        # everything else stays in rest and is always offered.
        segments = _path_segments(upstream_path)
        lists = [self.rest] if self.rest else []
        for depth in self.depths:
            if depth < len(segments) and (hit := self.by_segment.get((depth, segments[depth].casefold()))):
                lists.append(hit)
        if not lists:
            return ()
        merged = lists[0] if len(lists) == 1 else heapq.merge(*lists, key=_DECLARATION_ORDER)
        return (route for _, route in merged)


class _TrieNode:
    """Routes whose literal leading segments end here, and the nodes one literal segment deeper."""

    __slots__ = ("children", "routes")

    def __init__(self) -> None:
        self.routes: list[_IndexedRoute] = []
        self.children: dict[str, _TrieNode] = {}


def _literal_leading_segments(route: RouteConfig) -> tuple[str, ...]:
    """Casefolded segments a path must start with for this unversioned route to match it.

    Mirrors RouteConfig.match: an operation route matches the API prefix then the template path,
    segment by segment, and a segment that is a template parameter or wildcard matches anything,
    so only the literals before the first one constrain the path. A hand-authored route matches
    its prefix segments literally. A template that cannot be split is left unconstrained: it is
    offered every request, and raises from match() as it always did.
    """
    if route.url_template is None:
        return tuple(segment.casefold() for segment in _path_segments(route.path_prefix))
    try:
        template_path = _template_parts(route.url_template)[0]
    except ValueError:
        return ()
    literals: list[str] = []
    for segment in _path_segments(route.api_path_prefix or route.path_prefix) + _path_segments(template_path):
        if _template_parameter(segment) is not None:
            break
        literals.append(segment.casefold())
    return tuple(literals)


def _build_trie(entries: Iterable[_IndexedRoute]) -> _TrieNode:
    root = _TrieNode()
    for entry in entries:
        node = root
        for segment in _literal_leading_segments(entry[1]):
            node = node.children.setdefault(segment, _TrieNode())
        node.routes.append(entry)
    return root


def _trie_candidates(root: _TrieNode, upstream_path: str) -> Iterable[_IndexedRoute]:
    """The routes that can match the path, in declaration order: those stored along its segments."""
    node = root
    lists = [node.routes] if node.routes else []
    for segment in _path_segments(upstream_path):
        child = node.children.get(segment.casefold())
        if child is None:
            break
        node = child
        if node.routes:
            lists.append(node.routes)
    if not lists:
        return ()
    return lists[0] if len(lists) == 1 else heapq.merge(*lists, key=_DECLARATION_ORDER)


@dataclass(frozen=True)
class _RouteIndex:
    """A declaration-ordered superset pre-filter over one routes list.

    It holds only what the five indexed RouteConfig fields and list order
    determine. Hosts, protocols, methods, gateways, online state and version
    set schemes are still checked live on every survivor.
    """

    generation: int
    routes: list[RouteConfig]
    snapshot: tuple[RouteConfig, ...]
    unversioned: _TrieNode
    version_groups: tuple[tuple[_IndexedRoute, ...], ...]
    exact: dict[tuple[str, str | None], _VersionBucket]
    folded: dict[tuple[str, str], _VersionBucket]

    def is_current(self, routes: Sequence[RouteConfig]) -> bool:
        # Identity, not pydantic equality: a replaced or reordered route
        # object must invalidate even when its fields compare equal.
        return (
            self.generation == route_index_generation()
            and self.routes is routes
            and len(routes) == len(self.snapshot)
            and all(map(operator.is_, routes, self.snapshot))
        )

    def version_candidates(
        self,
        version_set_id: str,
        scheme: ApiVersioningScheme,
        requested_version: str | None,
        upstream_path: str,
    ) -> Iterable[RouteConfig]:
        # Mirrors _match_versioned_candidate: Segment versions compare
        # case-insensitively; otherwise exact, with None selecting the Original.
        if scheme != ApiVersioningScheme.Query and requested_version is not None:
            bucket = self.folded.get((version_set_id, requested_version.casefold()))
        else:
            bucket = self.exact.get((version_set_id, requested_version))
        return () if bucket is None else bucket.candidates(upstream_path)


def _bucket(entries: list[_IndexedRoute]) -> _VersionBucket:
    by_segment: dict[tuple[int, str], list[_IndexedRoute]] = {}
    rest: list[_IndexedRoute] = []
    for entry in entries:
        route = entry[1]
        if route.url_template is not None:
            prefix_segments = _path_segments(route.api_path_prefix or route.path_prefix)
            operation_segments = _path_segments(_template_parts(route.url_template)[0])
            depth = len(prefix_segments)
            if operation_segments and _template_parameter(operation_segments[0]) is None:
                by_segment.setdefault((depth, operation_segments[0].casefold()), []).append(entry)
                continue
        rest.append(entry)
    depths = tuple(sorted({depth for depth, _ in by_segment}))
    return _VersionBucket(by_segment=by_segment, depths=depths, rest=rest)


def _build_route_index(routes: list[RouteConfig], generation: int) -> _RouteIndex:
    unversioned: list[_IndexedRoute] = []
    groups: dict[tuple[str, str], list[_IndexedRoute]] = {}
    exact: dict[tuple[str, str | None], list[_IndexedRoute]] = {}
    folded: dict[tuple[str, str], list[_IndexedRoute]] = {}
    for index, route in enumerate(routes):
        version_set_id = route.api_version_set
        if not version_set_id:
            unversioned.append((index, route))
            continue
        groups.setdefault((version_set_id, route.api_path_prefix or route.path_prefix), []).append((index, route))
        exact.setdefault((version_set_id, route.api_version), []).append((index, route))
        if route.api_version:
            folded.setdefault((version_set_id, route.api_version.casefold()), []).append((index, route))
    return _RouteIndex(
        generation=generation,
        routes=routes,
        snapshot=tuple(routes),
        unversioned=_build_trie(unversioned),
        version_groups=tuple(tuple(group) for group in groups.values()),
        exact={key: _bucket(entries) for key, entries in exact.items()},
        folded={key: _bucket(entries) for key, entries in folded.items()},
    )


# Keyed by id(routes); each index keeps a strong reference to its list so the
# id cannot be reused while the entry exists. Bounded so replaced configs age out.
# A hit is one dict read and takes no lock. A miss builds outside the lock, then
# files the index and evicts under it: two threads that each picked the oldest key
# would otherwise both delete it (KeyError), and `next(iter(d))` while another
# thread inserts raises "dictionary changed size during iteration".
_ROUTE_INDEX_CACHE_SIZE = 8
_route_indexes: dict[int, _RouteIndex] = {}
_route_indexes_lock = threading.Lock()


def _route_index(routes: list[RouteConfig]) -> _RouteIndex:
    key = id(routes)
    index = _route_indexes.get(key)
    if index is not None and index.is_current(routes):
        return index
    index = _build_route_index(routes, route_index_generation())
    with _route_indexes_lock:
        _route_indexes.pop(key, None)
        _route_indexes[key] = index
        while len(_route_indexes) > _ROUTE_INDEX_CACHE_SIZE:
            del _route_indexes[next(iter(_route_indexes))]
    return index


def _available_versions(config: GatewayConfig, *, path: str, version_set: str) -> set[str]:
    versions: set[str] = set()
    for route in config.routes:
        if route.api_version_set != version_set:
            continue
        if not route.matches_api_path(path):
            continue
        if route.api_version:
            versions.add(route.api_version)
    return versions


def _version_matches(candidate: RouteConfig, requested_version: str, scheme: ApiVersioningScheme) -> bool:
    """A live gateway ignored case in a path or header version, not in a query one (2026-12-16)."""
    if scheme == ApiVersioningScheme.Query:
        return candidate.api_version == requested_version
    return bool(candidate.api_version and candidate.api_version.casefold() == requested_version.casefold())


def _request_scheme(request: Request) -> str:
    """Read the externally visible scheme, including the first proxy hop."""
    forwarded = request.headers.get("x-forwarded-proto", "")
    return (forwarded.split(",", 1)[0].strip() or request.url.scheme).casefold()


def _route_protocol_allowed(route: RouteConfig, request_scheme: str) -> bool:
    """Check an API's HTTP protocol restriction.

    The API resource reference documents the protocols field but not the
    reply. A live gateway answered 404 Resource not found (2026-12-16,
    tests/test_live_api_selection.py).
    https://learn.microsoft.com/en-us/rest/api/apimanagement/apis/create-or-update
    """
    if route.api_protocols is None:
        return True
    return request_scheme in {protocol.casefold() for protocol in route.api_protocols}


def api_admits_request(config: GatewayConfig, api: ApiConfig, request: Request) -> bool:
    """Whether a request under this API's path reaches the API, whatever its operations.

    A live gateway ran an API's on-error for an unmatched operation, but not when the scheme or the
    version ruled the API out. A query version that differed only in case found the API and no
    operation (2026-12-16, tests/test_live_api_selection.py).
    """
    if _request_scheme(request) not in {protocol.casefold() for protocol in api.protocols}:
        return False
    version_set = config.api_version_sets.get(api.api_version_set or "")
    if version_set is None:
        return True
    if version_set.versioning_scheme == ApiVersioningScheme.Header:
        requested = request.headers.get(version_set.version_header_name or "")
    elif version_set.versioning_scheme == ApiVersioningScheme.Query:
        requested = request.query_params.get(version_set.version_query_name or "")
    elif api.api_version is None:
        return True
    else:
        prefix = "/" + api.path.strip("/")
        requested = request.url.path[len(prefix) :].lstrip("/").split("/", 1)[0]
    return (requested or "").casefold() == (api.api_version or "").casefold()


def _read_version(request: Request, *, config: GatewayConfig, route: RouteConfig, path: str) -> tuple[str | None, str]:
    # Returns (version, upstream_path).
    version_set_id = route.api_version_set
    if not version_set_id:
        return None, path

    version_set = config.api_version_sets.get(version_set_id)
    if version_set is None:
        return None, path

    if version_set.versioning_scheme == ApiVersioningScheme.Header:
        header_name = version_set.version_header_name or ""
        version = request.headers.get(header_name)
        return version or None, path

    if version_set.versioning_scheme == ApiVersioningScheme.Query:
        query_name = version_set.version_query_name or ""
        version = request.query_params.get(query_name)
        return version or None, path

    # Segment scheme: treat the first segment after the API path as the version.
    prefix = (route.api_path_prefix or route.path_prefix).rstrip("/")
    remainder = path
    lowered_path = path.casefold()
    lowered_prefix = prefix.casefold()
    if prefix and (lowered_path == lowered_prefix or lowered_path.startswith(lowered_prefix + "/")):
        remainder = path[len(prefix) :]
    remainder = remainder.lstrip("/")
    first = remainder.split("/", 1)[0] if remainder else ""

    candidates = _available_versions(config, path=path, version_set=version_set_id)
    matching_version = next((candidate for candidate in candidates if candidate.casefold() == first.casefold()), None)
    if matching_version:
        # Strip the version segment for upstream routing to keep the internal API path stable.
        rest = remainder.split("/", 1)[1] if "/" in remainder else ""
        stripped = (prefix + "/" + rest) if rest else prefix
        stripped = stripped or "/"
        return matching_version, stripped
    return None, path


def _version_selected(candidate: RouteConfig, requested_version: str | None, scheme: ApiVersioningScheme) -> bool:
    """An unversioned request takes only the unversioned member; otherwise the version must match."""
    if requested_version is None:
        return candidate.api_version is None
    return _version_matches(candidate, requested_version, scheme)


def _match_versioned_candidate(
    candidate: RouteConfig,
    *,
    config: GatewayConfig,
    version_set_id: str,
    scheme: ApiVersioningScheme,
    requested_version: str | None,
    path: str,
    upstream_path: str,
    request: Request,
    request_scheme: str,
    request_hosts: list[str],
    gateway_id: str = MANAGED_GATEWAY_ID,
) -> RouteMatch | None:
    if candidate.api_version_set != version_set_id:
        return None
    if not _version_selected(candidate, requested_version, scheme):
        return None
    if not candidate.matches_api_path(path) or not _route_matches_host(candidate, request_hosts):
        return None
    if not _route_on_gateway(config, candidate, gateway_id):
        return None
    if not _route_protocol_allowed(candidate, request_scheme):
        return None
    api = config.apis.get(candidate.api_id or "")
    if api is not None and api.is_online is False:
        return None
    return candidate.match(method=request.method, path=upstream_path, query=request.query_params)


def _resolve_versioned_route(
    config: GatewayConfig,
    request: Request,
    *,
    route: RouteConfig,
    path: str,
    request_scheme: str,
    request_hosts: list[str],
    gateway_id: str = MANAGED_GATEWAY_ID,
    index: _RouteIndex | None = None,
) -> ResolvedRoute | None:
    """Pick the route for the API version this request asked for.

    A version set that does not exist, a request naming an unknown version, and
    a request without a version when no Original API exists are all "no route"
    rather than a fall-through to another version.
    """
    version_set_id = route.api_version_set
    version_set = config.api_version_sets.get(version_set_id) if version_set_id is not None else None
    if version_set_id is None or version_set is None:
        return None

    requested_version, upstream_path = _read_version(request, config=config, route=route, path=path)
    # The index only drops routes that _match_versioned_candidate would reject
    # and keeps declaration order, so the strict-greater rule below still
    # breaks exact ties the same way.
    candidates: Iterable[RouteConfig] = (
        config.routes
        if index is None
        else index.version_candidates(version_set_id, version_set.versioning_scheme, requested_version, upstream_path)
    )
    best: tuple[RouteMatch, RouteConfig] | None = None
    for candidate in candidates:
        match = _match_versioned_candidate(
            candidate,
            config=config,
            version_set_id=version_set_id,
            scheme=version_set.versioning_scheme,
            requested_version=requested_version,
            path=path,
            upstream_path=upstream_path,
            request=request,
            request_scheme=request_scheme,
            request_hosts=request_hosts,
            gateway_id=gateway_id,
        )
        if match is None:
            continue
        if best is None or match.precedence > best[0].precedence:
            best = (match, candidate)

    if best is None:
        return None
    match, candidate = best
    return ResolvedRoute(
        route=candidate,
        upstream_path=upstream_path,
        api_version=candidate.api_version if requested_version is not None else None,
        matched_parameters=match.parameters,
        matched_query_parameters=match.query_parameters,
        gateway_id=gateway_id,
    )


def _resolve_versioned_candidate(
    config: GatewayConfig,
    request: Request,
    *,
    route: RouteConfig,
    path: str,
    request_scheme: str,
    request_hosts: list[str],
    gateway_id: str = MANAGED_GATEWAY_ID,
    index: _RouteIndex | None = None,
) -> tuple[RouteMatch, ResolvedRoute] | None:
    resolved = _resolve_versioned_route(
        config,
        request,
        route=route,
        path=path,
        request_scheme=request_scheme,
        request_hosts=request_hosts,
        gateway_id=gateway_id,
        index=index,
    )
    if resolved is None:
        return None
    match = resolved.route.match(method=request.method, path=resolved.upstream_path, query=request.query_params)
    return (match, resolved) if match is not None else None


def _route_eligible(
    config: GatewayConfig, route: RouteConfig, *, request_scheme: str, request_hosts: list[str], gateway_id: str
) -> bool:
    if not _route_matches_host(route, request_hosts) or not _route_protocol_allowed(route, request_scheme):
        return False
    if not _route_on_gateway(config, route, gateway_id):
        return False
    api_config = config.apis.get(route.api_id or "")
    return not (api_config is not None and api_config.is_online is False)


def _resolve_route_candidate(
    config: GatewayConfig,
    request: Request,
    *,
    route: RouteConfig,
    path: str,
    request_scheme: str,
    request_hosts: list[str],
    version_cache: dict[tuple[str, str], tuple[RouteMatch, ResolvedRoute] | None],
    gateway_id: str = MANAGED_GATEWAY_ID,
) -> tuple[RouteMatch, ResolvedRoute] | None:
    if not _route_eligible(
        config, route, request_scheme=request_scheme, request_hosts=request_hosts, gateway_id=gateway_id
    ):
        return None
    if not route.api_version_set:
        match = route.match(method=request.method, path=path, query=request.query_params)
        if match is None:
            return None
        return match, ResolvedRoute(
            route=route,
            upstream_path=path,
            matched_parameters=match.parameters,
            matched_query_parameters=match.query_parameters,
            gateway_id=gateway_id,
        )
    if not route.matches_api_path(path):
        return None
    # Only the version set and effective API prefix vary between source routes
    # in a single request/host group. Retain the exact prefix spelling because
    # segment versioning uses it to construct the upstream path.
    version_key = (route.api_version_set, route.api_path_prefix or route.path_prefix)
    if version_key not in version_cache:
        version_cache[version_key] = _resolve_versioned_candidate(
            config,
            request,
            route=route,
            path=path,
            request_scheme=request_scheme,
            request_hosts=request_hosts,
            gateway_id=gateway_id,
        )
    return version_cache[version_key]


def _api_matches_revision_version(
    config: GatewayConfig, api_id: str, api: ApiConfig, request: Request, path: str
) -> bool:
    """Whether this same-path API is selected by the request's version selector."""
    candidate_config = config.model_copy(update={"apis": {api_id: api}, "routes": []})
    candidate_config.routes = candidate_config.materialize_routes()
    for route in candidate_config.routes:
        version_set_id = route.api_version_set
        version_set = candidate_config.api_version_sets.get(version_set_id or "")
        if version_set is None:
            continue
        requested_version, _ = _read_version(request, config=candidate_config, route=route, path=path)
        if requested_version is None:
            if route.api_version is None:
                return True
        elif _version_matches(route, requested_version, version_set.versioning_scheme):
            return True
    return False


def _select_api_revision(config: GatewayConfig, request: Request) -> tuple[GatewayConfig, str] | None:
    # APIM places the revision selector on the API path itself, before the
    # operation path. Resolve against that revision's saved API snapshot, then
    # match the normalized public path so the selector never reaches upstream.
    path = request.scope["path"]
    revision_match = re.match(r"^(.*?);rev=([^/]+)(/.*|$)", path, flags=re.IGNORECASE)
    if revision_match is None:
        return config, path
    api_path, revision_id, suffix = revision_match.groups()
    api_entries = [
        (api_id, candidate)
        for api_id, candidate in config.apis.items()
        if ("/" + candidate.path.strip("/")).rstrip("/").casefold() == (api_path.rstrip("/") or "/").casefold()
    ]
    normalized_path = f"{api_path}{suffix}"
    if len(api_entries) > 1:
        api_entries = [
            entry for entry in api_entries if _api_matches_revision_version(config, *entry, request, normalized_path)
        ]
    if len(api_entries) != 1:
        return None
    api_id, api = api_entries[0]
    revision = api.revisions.get(revision_id)
    if revision is None or revision.is_online is False or not revision.definition:
        return None
    # Ownership belongs to the API, not to a revision snapshot taken before the
    # API joined (or moved between) workspaces.
    revision_api = ApiConfig.model_validate(
        {**revision.definition, "revisions": api.revisions, "releases": api.releases, "workspace": api.workspace}
    )
    config = config.model_copy(update={"apis": {api_id: revision_api}, "routes": []})
    config.routes = config.materialize_routes()
    request.scope["path"] = normalized_path
    request.scope["raw_path"] = normalized_path.encode()
    return config, normalized_path


def _indexed_route_candidates(
    config: GatewayConfig,
    request: Request,
    *,
    index: _RouteIndex,
    path: str,
    request_scheme: str,
    request_hosts: list[str],
    gateway_id: str,
) -> list[tuple[RouteMatch, int, ResolvedRoute]]:
    return [
        *_unversioned_candidates(
            config,
            request,
            index=index,
            path=path,
            request_scheme=request_scheme,
            request_hosts=request_hosts,
            gateway_id=gateway_id,
        ),
        *_version_group_candidates(
            config,
            request,
            index=index,
            path=path,
            request_scheme=request_scheme,
            request_hosts=request_hosts,
            gateway_id=gateway_id,
        ),
    ]


def _unversioned_candidates(
    config: GatewayConfig,
    request: Request,
    *,
    index: _RouteIndex,
    path: str,
    request_scheme: str,
    request_hosts: list[str],
    gateway_id: str,
) -> list[tuple[RouteMatch, int, ResolvedRoute]]:
    candidates: list[tuple[RouteMatch, int, ResolvedRoute]] = []
    # Unversioned routes never read or write the version cache.
    no_version_cache: dict[tuple[str, str], tuple[RouteMatch, ResolvedRoute] | None] = {}
    for route_index, route in _trie_candidates(index.unversioned, path):
        candidate = _resolve_route_candidate(
            config,
            request,
            route=route,
            path=path,
            request_scheme=request_scheme,
            request_hosts=request_hosts,
            version_cache=no_version_cache,
            gateway_id=gateway_id,
        )
        if candidate is not None:
            candidates.append((candidate[0], route_index, candidate[1]))
    return candidates


def _version_group_candidates(
    config: GatewayConfig,
    request: Request,
    *,
    index: _RouteIndex,
    path: str,
    request_scheme: str,
    request_hosts: list[str],
    gateway_id: str,
) -> list[tuple[RouteMatch, int, ResolvedRoute]]:
    candidates: list[tuple[RouteMatch, int, ResolvedRoute]] = []
    # Every eligible member of a version group shares one version key, so the
    # linear loop gives each the same cached selection; only the lowest
    # declaration index can win the (precedence, -index) comparison.
    for group in index.version_groups:
        if not group[0][1].matches_api_path(path):
            continue
        for route_index, route in group:
            if not _route_eligible(
                config, route, request_scheme=request_scheme, request_hosts=request_hosts, gateway_id=gateway_id
            ):
                continue
            candidate = _resolve_versioned_candidate(
                config,
                request,
                route=route,
                path=path,
                request_scheme=request_scheme,
                request_hosts=request_hosts,
                gateway_id=gateway_id,
                index=index,
            )
            if candidate is not None:
                candidates.append((candidate[0], route_index, candidate[1]))
            break
    return candidates


def _linear_route_candidates(
    config: GatewayConfig,
    request: Request,
    *,
    path: str,
    request_scheme: str,
    request_hosts: list[str],
    version_cache: dict[tuple[str, str], tuple[RouteMatch, ResolvedRoute] | None],
    gateway_id: str,
) -> list[tuple[RouteMatch, int, ResolvedRoute]]:
    candidates: list[tuple[RouteMatch, int, ResolvedRoute]] = []
    for route_index, route in enumerate(config.routes):
        candidate = _resolve_route_candidate(
            config,
            request,
            route=route,
            path=path,
            request_scheme=request_scheme,
            request_hosts=request_hosts,
            version_cache=version_cache,
            gateway_id=gateway_id,
        )
        if candidate is not None:
            candidates.append((candidate[0], route_index, candidate[1]))
    return candidates


def resolve_route(config: GatewayConfig, request: Request, *, use_index: bool = True) -> ResolvedRoute | None:
    """Select the route for a request.

    `use_index=False` keeps the linear scan, which is the reference the route
    index is tested against.
    """
    selected = _select_api_revision(config, request)
    if selected is None:
        return None
    # A ;rev= request gets a per-request config with freshly built routes;
    # indexing those would never be reused, so they take the linear scan.
    index = _route_index(config.routes) if use_index and selected[0] is config else None
    config, path = selected
    request_host_groups = _request_host_candidate_groups(request)
    request_scheme = _request_scheme(request)
    if not request_host_groups:
        request_host_groups = [[]]

    for request_hosts in request_host_groups:
        # Both successful and missing selections are request-local. Host
        # fallback must rescan with its own host group, never a cached result
        # from a different forwarded or direct host.
        version_cache: dict[tuple[str, str], tuple[RouteMatch, ResolvedRoute] | None] = {}
        # The gateway is a property of the host group, like the version cache.
        app = request.scope.get("app")
        forced_gateway_id = getattr(getattr(app, "state", None), "gateway_id", None)
        gateway_id = (
            forced_gateway_id
            if forced_gateway_id is not None
            else (gateway_for_hosts(config, request_hosts) if config.workspace_gateways else MANAGED_GATEWAY_ID)
        )
        if index is not None:
            candidates = _indexed_route_candidates(
                config,
                request,
                index=index,
                path=path,
                request_scheme=request_scheme,
                request_hosts=request_hosts,
                gateway_id=gateway_id,
            )
        else:
            candidates = _linear_route_candidates(
                config,
                request,
                path=path,
                request_scheme=request_scheme,
                request_hosts=request_hosts,
                version_cache=version_cache,
                gateway_id=gateway_id,
            )

        if candidates:
            _, _, best_route = max(candidates, key=lambda item: (item[0].precedence, -item[1]))
            return best_route

    return None


def apply_claim_headers(headers: MutableMapping[str, str], claims: dict[str, Any]) -> None:
    headers["x-apim-user-object-id"] = str(claims.get("sub", ""))
    headers["x-apim-user-email"] = str(claims.get("email", ""))
    headers["x-apim-user-name"] = str(claims.get("name") or claims.get("preferred_username") or "")
    headers["x-apim-auth-method"] = "oidc"
    headers["x-ms-client-principal"] = build_client_principal(claims)
    headers["x-ms-client-principal-name"] = str(claims.get("preferred_username", ""))


def hop_by_hop_headers(connection_values: list[str]) -> set[str]:
    return HOP_BY_HOP_HEADERS | {
        name.strip().lower() for value in connection_values for name in value.split(",") if name.strip()
    }


def build_upstream_headers(
    request: Request,
    auth: AuthContext,
    *,
    inject_simulator_identity_headers: bool = False,
) -> dict[str, str]:
    excluded = hop_by_hop_headers(request.headers.getlist("connection")) | INTERNAL_UPSTREAM_HEADERS
    headers: dict[str, str] = {key: value for key, value in request.headers.items() if key.lower() not in excluded}

    client_host = request.client.host if request.client else ""
    incoming_forwarded_for = request.headers.get("x-forwarded-for", "").strip()
    if client_host:
        # Microsoft documents that APIM adds X-Forwarded-For and that a policy
        # cannot remove the client IP. The docs do not specify exact list
        # formatting, so use the standard comma-separated proxy form.
        headers["x-forwarded-for"] = (
            f"{incoming_forwarded_for}, {client_host}" if incoming_forwarded_for else client_host
        )

    if inject_simulator_identity_headers:
        apply_claim_headers(headers, auth.claims)

    if inject_simulator_identity_headers and auth.subscription is not None:
        headers["x-user-id"] = auth.subscription.id
        headers["x-user-name"] = auth.subscription.name
        if auth.subscription_products:
            headers["x-apim-products"] = ",".join(auth.subscription_products)

    return headers


def filter_response_headers(upstream_headers: dict[str, str]) -> dict[str, str]:
    connection_values = [value for key, value in upstream_headers.items() if key.lower() == "connection"]
    excluded = hop_by_hop_headers(connection_values)
    return {key: value for key, value in upstream_headers.items() if key.lower() not in excluded}


def build_user_payload(auth: AuthContext, issuer: str | None, audience: str | None) -> dict[str, Any]:
    claims = auth.claims
    return {
        "name": claims.get("name") or claims.get("preferred_username"),
        "email": claims.get("email"),
        "preferred_username": claims.get("preferred_username"),
        "sub": claims.get("sub"),
        "issuer": issuer or claims.get("iss"),
        "aud": audience or claims.get("aud"),
        "subscription": auth.subscription.model_dump() if auth.subscription is not None else None,
        "products": list(auth.subscription_products),
    }
