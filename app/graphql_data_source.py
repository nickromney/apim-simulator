"""Runs a field resolver's `http-data-source` policy: one HTTP request, and what its reply says."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import replace
from functools import lru_cache
from typing import TYPE_CHECKING, Any, NamedTuple
from urllib.parse import parse_qs, urlencode, urlsplit
from xml.etree import ElementTree as XmlTree

import httpx

from app.graphql_resolver_policy import resolver_root
from app.newtonsoft_json import write_compact

if TYPE_CHECKING:
    from app.graphql_resolvers import GraphQLResolverConfig

# A resolver's expressions read these as null: a live gateway gives it no API, operation, caller or
# deployment (2026-12-17, tests/test_live_graphql.py).
_NOT_FOR_RESOLVERS = (
    "_expression_api",
    "_expression_operation",
    "_expression_product",
    "_expression_subscription",
    "_expression_user",
    "_expression_workspace",
    "_api_service_url",
    "_matched_parameters",
    "_rewrite_uri_applied",
    "subscription_id",
    "selected_backend_url",
    "selected_backend_id",
)


class SharedReplies:
    """What backends answered during one GraphQL call.

    A request equal in method, address, headers and body to one that succeeded is not sent again, whichever
    field or resolver asks. One that failed is (a live gateway, 2026-12-17).
    """

    def __init__(self) -> None:
        self._replies: dict[Any, httpx.Response] = {}
        self._turns: dict[Any, asyncio.Lock] = {}

    async def get(self, request: httpx.Request, client: httpx.AsyncClient) -> httpx.Response:
        key = (request.method, request.url, tuple(request.headers.raw), request.content)
        async with self._turns.setdefault(key, asyncio.Lock()):
            if key in self._replies:
                return self._replies[key]
            response = await client.send(request)
            if response.is_success:
                self._replies[key] = response
            return response


class RefusedByBackend(Exception):
    """The backend answered with something other than a 2xx."""


class FieldCall(NamedTuple):
    """What a resolver's policies read about the field they resolve."""

    arguments: dict[str, Any] | None
    parent: Any
    query: str
    operation: str
    variables: dict[str, Any]

    def body(self) -> bytes:
        """The request body a resolver's policies read. `arguments` is there when the field declares some."""
        body = {"query": self.query, "operationName": self.operation, "variables": self.variables}
        if self.arguments is not None:
            body["arguments"] = self.arguments
        return write_compact(body).encode("utf-8", "surrogatepass")


@lru_cache(maxsize=512)
def _section_xml(xml: str, section: str) -> str:
    """One part of a resolver's policy, as the gateway section that runs the same elements."""
    source = resolver_root(xml).find(
        {"inbound": "http-request", "backend": "backend", "outbound": "http-response"}[section]
    )
    policy = XmlTree.Element("policies")
    target = XmlTree.SubElement(policy, section)
    for child in list(source) if source is not None else []:
        if child.tag not in {"set-method", "set-url"}:
            target.append(deepcopy(child))
    return XmlTree.tostring(policy, encoding="unicode")


def resolver_policy(xml: str, section: str, cfg: Any) -> Any:
    from app.policy import parse_policies_xml

    return parse_policies_xml(_section_xml(xml, section), gateway_config=cfg, policy_fragments=cfg.policy_fragments)


def _resolver_request(call: FieldCall, original: Any, method: str) -> Any:
    from app.policy import MultiValueMap, PolicyRequest

    variables = {name: value for name, value in original.variables.items() if name not in _NOT_FOR_RESOLVERS}
    headers = original.headers.copy()
    seen = original.variables.get("_request_headers")
    variables.update(
        _graphql_arguments=call.arguments or {},
        _graphql_parent=call.parent or {},
        _request_headers=MultiValueMap(seen or headers),
    )
    req = PolicyRequest(
        method=method,
        path="/",
        query={},
        headers=headers,
        variables=variables,
        body=call.body(),
        policy_variables=dict(original.policy_variables),
    )
    # context.Response is there before the call is made: a 200 with nothing in it.
    req.response_status_code = 200
    return req


def _address(req: Any, url: str) -> None:
    from app.policy import MultiValueMap

    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise ValueError("Resolver set-url must resolve to an HTTP(S) URL")
    req.path, req.query = parts.path, MultiValueMap(parse_qs(parts.query, keep_blank_values=True))
    req.variables.update(
        _request_query=req.query, _request_path=req.path, original_request_url=url, forwarded_host=parts.netloc
    )


def _url(req: Any, url: str) -> httpx.URL:
    backend = req.variables.get("selected_backend_url")
    result = httpx.URL(backend or url)
    path = result.path.rstrip("/") + "/" + req.path.lstrip("/") if backend else req.path
    return result.copy_with(path=path, query=urlencode(req.query.as_pairs()).encode() or None)


def _spelled(headers: httpx.Headers) -> dict[str, str]:
    """The backend's headers, with the names as it wrote them."""
    return {name.decode("latin-1"): value.decode("latin-1") for name, value in headers.raw}


async def call_data_source(
    resolver: GraphQLResolverConfig, call: FieldCall, original: Any, runtime: Any, shared: SharedReplies
) -> str:
    """The text the field's backend answered, after the resolver's `http-response` policies."""
    from app.policy import (
        MultiValueMap,
        apply_backend_async,
        apply_inbound_async,
        apply_outbound_async,
        render_policy_value,
    )
    from app.policy_callouts import build_outgoing_request

    xml, cfg = resolver.policies_xml, runtime.gateway_config
    scope = f"resolver:{resolver.type_name}/{resolver.field_name}"
    source = resolver_root(xml)
    req = _resolver_request(call, original, source.findtext("http-request/set-method") or "GET")
    url = render_policy_value(source.findtext("http-request/set-url") or "", req, runtime).strip()
    _address(req, url)
    if await apply_inbound_async([replace(resolver_policy(xml, "inbound", cfg), scope=scope)], req, runtime):
        raise ValueError("Resolver request policy ended before its HTTP data source")
    await apply_backend_async([resolver_policy(xml, "backend", cfg)], req, runtime)
    timeout = req.variables.get("_forward_request_timeout_seconds", runtime.timeout_seconds)
    caller = str(original.variables.get("client_ip") or "")
    outgoing = build_outgoing_request(
        runtime.http_client,
        req.method,
        str(_url(req, url)),
        headers=req.headers,
        body=req.body if req.method not in {"GET", "HEAD"} else None,
        timeout=timeout,
        caller=caller,
    )
    response = await shared.get(outgoing, runtime.http_client)
    if not response.is_success:
        raise RefusedByBackend(f"the backend answered {response.status_code}")
    req.response_status_code, req.response_body = response.status_code, response.content
    req.response_headers = req.headers = MultiValueMap(_spelled(response.headers))
    # By now the gateway has added its own header to the request, and the policies can see it.
    req.variables["_caller_forwarded_for"] = caller
    req.variables["_request_headers"].set_list("X-Forwarded-For", [caller])
    override = await apply_outbound_async([replace(resolver_policy(xml, "outbound", cfg), scope=scope)], req, runtime)
    return (req.response_body if override is None else override.body).decode("utf-8", "replace")
