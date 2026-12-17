"""Local schema-driven GraphQL APIs and independent HTTP field resolvers."""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import replace
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit
from xml.etree import ElementTree as XmlTree

import httpx
from defusedxml import ElementTree
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from app.graphql_errors import (
    UnreadableGraphQLRequest,
    UnresolvedField,
    error_entry,
    field_error,
    reply_json,
    syntax_error,
    unresolved,
    validation_errors,
    variable_error,
)
from app.policy_rawxml import parse_policy_xml

_LOG = logging.getLogger("apim-simulator")


class GraphQLResolverConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    type_name: str
    field_name: str
    description: str | None = None
    policies_xml: str


class GraphQLApiConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_document: str = Field(min_length=1, max_length=1048576)
    resolvers: dict[str, GraphQLResolverConfig] = Field(default_factory=dict)


def _resolver_root(xml: str) -> Any:
    try:
        root = parse_policy_xml(xml)
    except ElementTree.ParseError as exc:
        raise ValueError("Invalid resolver policy XML") from exc
    if root.tag != "http-data-source":
        raise ValueError("Resolver policy must have an http-data-source root")
    request = root.find("http-request")
    if request is None or request.find("set-method") is None or request.find("set-url") is None:
        raise ValueError("HTTP resolver requires http-request, set-method, and set-url")
    if any(child.tag not in {"http-request", "backend", "http-response"} for child in root):
        raise ValueError("Invalid element in HTTP resolver")
    return root


def _resolver_policy(root: Any, section: str, cfg: Any) -> Any:
    from app.policy import parse_policies_xml

    source = root.find({"inbound": "http-request", "backend": "backend", "outbound": "http-response"}[section])
    policy = XmlTree.Element("policies")
    target = XmlTree.SubElement(policy, section)
    for child in list(source) if source is not None else []:
        if child.tag not in {"set-method", "set-url"}:
            target.append(deepcopy(child))
    return parse_policies_xml(
        XmlTree.tostring(policy, encoding="unicode"), gateway_config=cfg, policy_fragments=cfg.policy_fragments
    )


def validate_graphql_api(graphql_api: GraphQLApiConfig, cfg: Any) -> None:
    from graphql import build_schema, validate_schema

    try:
        schema = build_schema(graphql_api.schema_document)
        errors = validate_schema(schema)
        if errors:
            raise ValueError(errors[0].message)
        pairs = [(resolver.type_name, resolver.field_name) for resolver in graphql_api.resolvers.values()]
        if len(pairs) != len(set(pairs)):
            raise ValueError("Only one resolver may target a type and field")
        for resolver in graphql_api.resolvers.values():
            root = _resolver_root(resolver.policies_xml)
            _resolver_policy(root, "inbound", cfg)
            _resolver_policy(root, "backend", cfg)
            _resolver_policy(root, "outbound", cfg)
    except Exception as exc:
        if isinstance(exc, ValueError):
            raise
        raise ValueError(str(exc)) from exc


def _resolver_url(req: Any, url: str) -> httpx.URL:
    backend = req.variables.get("selected_backend_url")
    result = httpx.URL(backend or url)
    path = result.path.rstrip("/") + "/" + req.path.lstrip("/") if backend else req.path
    return result.copy_with(path=path, query=urlencode(req.query.as_pairs()).encode())


def _resolver_body(arguments: dict[str, Any], info: Any, query: str, variables: dict[str, Any]) -> bytes:
    """The request body a resolver's policies read, as a live gateway built it (2026-12-17).

    It named an unnamed mutation `Mutation`; what it calls a named operation was not recorded.
    """
    operation = info.operation.name.value if info.operation.name else info.operation.operation.value.capitalize()
    body = {"query": query, "operationName": operation, "variables": variables, "arguments": arguments}
    return json.dumps(body).encode()


async def _run_http_resolver(
    resolver: GraphQLResolverConfig,
    parent: Any,
    arguments: dict[str, Any],
    info: Any,
    original: Any,
    runtime: Any,
    query: str,
    query_variables: dict[str, Any],
) -> Any:
    from graphql import GraphQLScalarType, get_named_type

    from app.policy import (
        MultiValueMap,
        PolicyRequest,
        apply_backend_async,
        apply_inbound_async,
        apply_outbound_async,
        render_policy_value,
    )

    root = _resolver_root(resolver.policies_xml)
    request = root.find("http-request")
    variables = dict(original.variables)
    variables.update(_graphql_arguments=arguments, _graphql_parent=parent)
    variables.pop("selected_backend_url", None)
    variables.pop("selected_backend_id", None)
    request_headers = original.headers.copy()
    variables["_request_headers"] = request_headers
    req = PolicyRequest(
        method="GET",
        path="/",
        query={},
        headers=request_headers,
        variables=variables,
        body=_resolver_body(arguments, info, query, query_variables),
    )
    req.method = render_policy_value(request.find("set-method").text or "", req, runtime).upper()
    url = render_policy_value(request.find("set-url").text or "", req, runtime).strip()
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise ValueError("Resolver set-url must resolve to an HTTP(S) URL")
    req.path = parts.path
    req.query = MultiValueMap(parse_qs(parts.query, keep_blank_values=True))
    variables["_request_query"] = req.query
    variables["_request_path"] = req.path
    policy = _resolver_policy(root, "inbound", runtime.gateway_config)
    policy = replace(policy, scope=f"resolver:{resolver.type_name}/{resolver.field_name}")
    early = await apply_inbound_async([policy], req, runtime)
    if early is not None:
        raise ValueError("Resolver request policy ended before its HTTP data source")
    backend = _resolver_policy(root, "backend", runtime.gateway_config)
    await apply_backend_async([backend], req, runtime)
    response = await runtime.http_client.request(
        req.method,
        _resolver_url(req, url),
        headers=[(name, value) for name, value in req.headers.as_header_pairs() if name.lower() != "content-length"],
        content=req.body if req.method not in {"GET", "HEAD"} else None,
        timeout=req.variables.get("_forward_request_timeout_seconds", runtime.timeout_seconds),
    )
    response.raise_for_status()
    req.response_status_code = response.status_code
    req.response_body = response.content
    req.response_headers = MultiValueMap(dict(response.headers))
    req.headers = req.response_headers
    if root.find("http-response") is not None:
        policy = _resolver_policy(root, "outbound", runtime.gateway_config)
        policy = replace(policy, scope=f"resolver:{resolver.type_name}/{resolver.field_name}")
        override = await apply_outbound_async([policy], req, runtime)
        if override is not None:
            req.response_body = override.body
    text = req.response_body.decode("utf-8")
    # A String field can return the documented raw HTTP string. Object/list
    # fields consume the JSON text before schema projection and serialization.
    named_type = get_named_type(info.return_type)
    if isinstance(named_type, GraphQLScalarType) and named_type.name == "String":
        return text
    return json.loads(text)


def unresolvable_response(method: str) -> httpx.Response:
    """A live gateway's reply when an API has neither resolvers nor a service URL, byte for byte."""
    body = {
        "statusCode": 400,
        "message": "Resolvers are not defined and a service url is not configured",
        "activityId": str(uuid.uuid4()),
    }
    return httpx.Response(
        400,
        content=json.dumps(body, separators=(",", ":")).encode(),
        headers={"content-type": "application/json"},
        extensions={"reason_phrase": b"CannotResolveData"},
        request=httpx.Request(method, "http://apim.local"),
    )


def _read_request(req: Any) -> tuple[str | None, dict[str, Any]]:
    """The query and variables, or the refusal a live gateway gave (2026-12-17, tests/test_live_graphql.py)."""
    from app.policy_schema import _unreadable_json

    media_type = str(req.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if media_type not in {"application/json", "application/graphql"}:
        raise UnreadableGraphQLRequest(
            "Unspecified content type, application/json is expected", reason="UnspecifiedContentType"
        )
    text = req.body.decode("utf-8", "replace")
    if not text.strip():
        raise UnreadableGraphQLRequest("The query was not specified", reason="EmptyRequestBody")
    if media_type == "application/graphql":
        return text, {}
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise UnreadableGraphQLRequest(_unreadable_json(text, exc), reason="Newtonsoft.Json") from exc
    if not isinstance(payload, dict):
        raise UnreadableGraphQLRequest("The request body is not a JSON object")
    query, variables = payload.get("query"), payload.get("variables")
    if not isinstance(variables, dict | None) or not isinstance(query, str | None):
        raise UnreadableGraphQLRequest("The query is not a string, or the variables are not an object")
    return query, variables or {}


def _checked_document(schema: Any, query: str | None) -> tuple[Any, dict[str, Any] | None]:
    """The parsed query, or the reply that says why it cannot run."""
    from graphql import GraphQLSyntaxError, OperationDefinitionNode, OperationType, parse, validate

    if query is None:
        return None, {"errors": [error_entry("GraphQL query is missing.")]}
    if not query.strip():
        return None, {"errors": [error_entry("Document does not contain any operations.")]}
    try:
        document = parse(query)
    except GraphQLSyntaxError as exc:
        return None, {"errors": [syntax_error(exc)]}
    operations = [node for node in document.definitions if isinstance(node, OperationDefinitionNode)]
    if not operations:
        return None, {"errors": [error_entry("Document does not contain any operations.")]}
    kind = operations[0].operation
    if schema.get_root_type(kind) is None:
        plural = {OperationType.MUTATION: "mutations", OperationType.SUBSCRIPTION: "subscriptions"}.get(kind, "queries")
        return None, {"errors": [error_entry(f"Schema is not configured for {plural}")], "data": None}
    if errors := validate(schema, document):
        return None, {"errors": validation_errors(errors)}
    return document, None


def _must_be_object(value: Any, return_type: Any) -> None:
    from graphql import get_nullable_type, is_composite_type

    if value is not None and not isinstance(value, dict) and is_composite_type(get_nullable_type(return_type)):
        raise ValueError("The resolver's reply is not an object")


async def _graphql_reply(graphql_api: GraphQLApiConfig, req: Any, runtime: Any) -> dict[str, Any]:
    from graphql import OperationDefinitionNode, build_schema, execute

    query, variables = _read_request(req)
    schema = build_schema(graphql_api.schema_document)
    document, refused = _checked_document(schema, query)
    if refused is not None or query is None:
        return refused or {}
    resolvers = {(resolver.type_name, resolver.field_name): resolver for resolver in graphql_api.resolvers.values()}
    refused_by_backend: list[dict[str, Any]] = []

    async def resolve(parent: Any, info: Any, **arguments: Any) -> Any:
        place = info.parent_type.name, info.field_name
        resolver = resolvers.get(place)
        if resolver is None:
            if not isinstance(parent, dict) or info.field_name not in parent:
                raise UnresolvedField(unresolved(*place))
            return parent[info.field_name]
        try:
            value = await _run_http_resolver(resolver, parent, arguments, info, req, runtime, query, variables)
        except httpx.HTTPStatusError as exc:
            _LOG.warning("graphql resolver %s/%s: the backend answered %s", *place, exc.response.status_code)
            refused_by_backend.append(error_entry(unresolved(*place)))
            return None
        _must_be_object(value, info.return_type)
        return value

    # A live gateway ran the first operation, whatever `operationName` said.
    first = next(node for node in document.definitions if isinstance(node, OperationDefinitionNode))
    outcome = execute(
        schema,
        document,
        variable_values=variables,
        operation_name=first.name.value if first.name else None,
        field_resolver=resolve,
    )
    result = await outcome if isinstance(outcome, Awaitable) else outcome
    errors = result.errors or []
    if any(error.path is None for error in errors):
        return {"errors": [variable_error(error, variables) for error in errors]}
    for error in errors:
        _LOG.warning("graphql field %s failed: %s", ".".join(map(str, error.path or [])), error.message)
    entries = refused_by_backend + [field_error(error) for error in errors]
    return {"errors": entries, "data": result.data} if entries else {"data": result.data}


async def execute_graphql_request(graphql_api: GraphQLApiConfig, req: Any, runtime: Any) -> httpx.Response:
    """Answer a GraphQL call. An invalid query or a failed resolver is still a 200, as on a live gateway.

    Raises `UnreadableGraphQLRequest` when the body cannot be read as a GraphQL request.
    """
    reply = await _graphql_reply(graphql_api, req, runtime)
    return httpx.Response(
        200,
        content=reply_json(reply),
        headers={"content-type": "application/json"},
        request=httpx.Request(req.method, "http://apim.local"),
    )


def build_graphql_management_router(*, require_management_plane: Callable[[], Any]) -> APIRouter:  # noqa: C901 - route declarations; see docs/complexity.md
    from app.config import OperationConfig
    from app.security import require_management_access

    router = APIRouter()

    def api_config(request: Request, api_id: str) -> tuple[Any, Any]:
        require_management_access(request)
        cfg = request.app.state.gateway_config.model_copy(deep=True)
        api = cfg.apis.get(api_id)
        if api is None:
            raise HTTPException(status_code=404, detail="API not found")
        return cfg, api

    def persist(cfg: Any) -> None:
        try:
            require_management_plane().persist_or_apply_config(cfg)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.put("/apim/management/apis/{api_id}/graphql")
    async def import_schema(request: Request, api_id: str, body: GraphQLApiConfig) -> dict[str, Any]:
        cfg, api = api_config(request, api_id)
        api.graphql = body
        api.operations = {"graphql": OperationConfig(name="GraphQL", method="POST", url_template="/")}
        persist(cfg)
        return body.model_dump(mode="json")

    @router.get("/apim/management/apis/{api_id}/graphql")
    async def get_schema(request: Request, api_id: str) -> dict[str, Any]:
        _, api = api_config(request, api_id)
        if api.graphql is None:
            raise HTTPException(status_code=404, detail="GraphQL schema not found")
        return api.graphql.model_dump(mode="json")

    @router.get("/apim/management/apis/{api_id}/resolvers")
    async def list_resolvers(request: Request, api_id: str) -> list[dict[str, Any]]:
        _, api = api_config(request, api_id)
        if api.graphql is None:
            raise HTTPException(status_code=404, detail="GraphQL schema not found")
        from graphql import build_schema

        schema = build_schema(api.graphql.schema_document)
        return [
            {
                "id": id,
                **resolver.model_dump(mode="json"),
                "linked": resolver.field_name in getattr(schema.get_type(resolver.type_name), "fields", {}),
            }
            for id, resolver in api.graphql.resolvers.items()
        ]

    @router.put("/apim/management/apis/{api_id}/resolvers/{resolver_id}")
    async def put_resolver(
        request: Request, api_id: str, resolver_id: str, body: GraphQLResolverConfig
    ) -> dict[str, Any]:
        cfg, api = api_config(request, api_id)
        if api.graphql is None:
            raise HTTPException(status_code=400, detail="Import a GraphQL schema before creating resolvers")
        api.graphql.resolvers[resolver_id] = body
        persist(cfg)
        return {"id": resolver_id, **body.model_dump(mode="json")}

    @router.delete("/apim/management/apis/{api_id}/resolvers/{resolver_id}")
    async def delete_resolver(request: Request, api_id: str, resolver_id: str) -> dict[str, Any]:
        cfg, api = api_config(request, api_id)
        if api.graphql is None or resolver_id not in api.graphql.resolvers:
            raise HTTPException(status_code=404, detail="GraphQL resolver not found")
        del api.graphql.resolvers[resolver_id]
        persist(cfg)
        return {"deleted": True, "id": resolver_id}

    return router
