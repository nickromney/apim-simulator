"""Runs a GraphQL call as a live gateway does: what it refuses, what it resolves and what it reports.

Recorded on 2026-12-17; tests/test_live_graphql.py replays every case.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import Awaitable, Iterable
from typing import TYPE_CHECKING, Any, NamedTuple

import httpx
from graphql import (
    DocumentNode,
    FieldNode,
    FragmentDefinitionNode,
    GraphQLBoolean,
    GraphQLEnumType,
    GraphQLList,
    GraphQLNonNull,
    GraphQLObjectType,
    GraphQLSchema,
    GraphQLSyntaxError,
    InlineFragmentNode,
    OperationDefinitionNode,
    OperationType,
    SelectionSetNode,
    get_named_type,
    is_abstract_type,
    is_composite_type,
    parse,
)

from app.graphql_data_source import FieldCall, RefusedByBackend, SharedReplies, call_data_source
from app.graphql_errors import UnreadableGraphQLRequest, error_entry, reply_json
from app.graphql_inputs import argument_values, literal_value, variable_values
from app.graphql_introspection import described
from app.graphql_outputs import value_in_object, value_of_reply
from app.graphql_request import GraphQLBody, UnreadableRequestBody, read_graphql_body
from app.graphql_rules import broken_rules
from app.graphql_schema import load_schema
from app.graphql_syntax import syntax_fault

if TYPE_CHECKING:
    from app.graphql_resolvers import GraphQLApiConfig

_LOG = logging.getLogger("apim-simulator")


class _Outcome(NamedTuple):
    """A value with what went wrong below it. `spreads` when a null is not allowed here."""

    value: Any = None
    errors: tuple[dict[str, Any], ...] = ()
    spreads: bool = False


class _Field(NamedTuple):
    """A field being resolved. Fields of the same response name merge, so `nodes` can be several."""

    parent_type: GraphQLObjectType
    nodes: list[FieldNode]
    path: tuple[str | int, ...]

    @property
    def name(self) -> str:
        return self.nodes[0].name.value

    def failed(self) -> _Outcome:
        name = next(step for step in reversed(self.path) if isinstance(step, str))
        return _Outcome(errors=(error_entry(f"Error trying to resolve field '{name}'.", list(self.path)),))

    def missing(self, *, by_backend: bool = False) -> _Outcome:
        """Nothing gave a value. An error the backend caused has no path."""
        message = f"Could not resolve value for path {self.parent_type.name}/{self.name}."
        return _Outcome(errors=(error_entry(message, None if by_backend else list(self.path)),))


class _Call(NamedTuple):
    """What every field of one operation shares."""

    api: GraphQLApiConfig
    schema: GraphQLSchema
    fragments: dict[str, FragmentDefinitionNode]
    root: str
    query: str
    variables: dict[str, Any]
    original: Any
    runtime: Any
    shared: SharedReplies

    def definition(self, field: _Field) -> Any:
        return self.schema.get_field(field.parent_type, field.name)

    def resolver(self, field: _Field) -> Any:
        place = field.parent_type.name, field.name
        return next(
            (item for item in self.api.resolvers.values() if (item.type_name, item.field_name) == place),
            None,
        )

    def has_resolvers(self, type_: Any) -> bool:
        return any(item.type_name == type_.name for item in self.api.resolvers.values())


async def _all(waiting: Iterable[Awaitable[_Outcome]], *, together: bool) -> list[_Outcome]:
    """Fields with resolvers run together. The others never wait, so they need no tasks."""
    return list(await asyncio.gather(*waiting)) if together else [await one for one in waiting]


def _included(call: _Call, node: Any) -> bool:
    for directive in node.directives or ():
        if directive.name.value in {"skip", "include"}:
            condition = literal_value(GraphQLBoolean, directive.arguments[0].value, call.variables)
            if condition is (directive.name.value == "skip"):
                return False
    return True


def _applies(call: _Call, condition: Any, type_: GraphQLObjectType) -> bool:
    wanted = call.schema.get_type(condition.name.value) if condition else type_
    return wanted is type_ or (is_abstract_type(wanted) and call.schema.is_sub_type(wanted, type_))


def _collect(
    call: _Call,
    type_: GraphQLObjectType,
    selection_set: SelectionSetNode | None,
    found: dict[str, list[FieldNode]],
    seen: set[str],
) -> dict[str, list[FieldNode]]:
    """The fields selected for an object, by response name."""
    for node in selection_set.selections if selection_set else ():
        if not _included(call, node):
            continue
        if isinstance(node, FieldNode):
            found.setdefault(node.alias.value if node.alias else node.name.value, []).append(node)
            continue
        fragment: Any = node
        if not isinstance(node, InlineFragmentNode):
            name = getattr(node, "name").value  # noqa: B009 # a spread is the only other kind of selection
            if name in seen:
                continue
            seen.add(name)
            fragment = call.fragments[name]
        if _applies(call, fragment.type_condition, type_):
            _collect(call, type_, fragment.selection_set, found, seen)
    return found


async def _object(
    call: _Call,
    type_: GraphQLObjectType,
    selected: Iterable[FieldNode | OperationDefinitionNode],
    value: Any,
    path: tuple[str | int, ...] = (),
) -> _Outcome:
    fields: dict[str, list[FieldNode]] = {}
    seen: set[str] = set()
    for node in selected:
        _collect(call, type_, node.selection_set, fields, seen)
    together = call.has_resolvers(type_) and type_ is not call.schema.mutation_type
    outcomes = await _all(
        (_field(call, _Field(type_, nodes, (*path, name)), value) for name, nodes in fields.items()),
        together=together,
    )
    errors = tuple(error for outcome in outcomes for error in outcome.errors)
    if any(outcome.spreads for outcome in outcomes):
        return _Outcome(errors=errors)
    return _Outcome(dict(zip(fields, [outcome.value for outcome in outcomes], strict=True)), errors)


_ABSENT = object()  # a field that nothing supplies, as opposed to one supplied as null


async def _field_value(call: _Call, field: _Field, definition: Any, parent: Any) -> Any:
    type_ = definition.type
    resolver = call.resolver(field)
    if read := described(field.parent_type, field.name):
        return read(call.schema, parent, argument_values(definition, field.nodes[0], call.variables) or {})
    if resolver is not None:
        return value_of_reply(type_, await _resolved(call, field, resolver, parent))
    if isinstance(parent, dict) and field.name in parent:
        return value_in_object(type_, parent[field.name])
    return _ABSENT


async def _field(call: _Call, field: _Field, parent: Any) -> _Outcome:
    if field.name == "__typename":
        return _Outcome(field.parent_type.name)
    definition = call.definition(field)
    type_ = definition.type
    try:
        value = await _field_value(call, field, definition, parent)
        if value is _ABSENT:
            return _spread(type_, field.failed() if isinstance(parent, list) else field.missing())
    except RefusedByBackend as exc:
        _LOG.warning("graphql resolver %s/%s: %s", field.parent_type.name, field.name, exc)
        refused = field.missing(by_backend=True)
        # A field that may not be null fails a second time, for being null.
        more = field.failed().errors if isinstance(type_, GraphQLNonNull) else ()
        return _spread(type_, refused._replace(errors=refused.errors + more))
    except UnreadableGraphQLRequest:
        raise
    except Exception as exc:
        # The gateway hides the cause from the caller.
        _LOG.warning("graphql field %s failed: %s: %s", ".".join(map(str, field.path)), type(exc).__name__, exc)
        return _spread(type_, field.failed())
    return await _completed(call, type_, value, field)


async def _resolved(call: _Call, field: _Field, resolver: Any, parent: Any) -> str:
    arguments = argument_values(call.definition(field), field.nodes[0], call.variables)
    wanted = FieldCall(arguments, parent, call.query, call.root, call.variables)
    return await call_data_source(resolver, wanted, call.original, call.runtime, call.shared)


def _spread(type_: Any, outcome: _Outcome) -> _Outcome:
    return outcome._replace(spreads=isinstance(type_, GraphQLNonNull))


async def _completed(call: _Call, type_: Any, value: Any, field: _Field) -> _Outcome:
    """The value as the query asked for it, with null where it is not what the schema says."""
    if isinstance(type_, GraphQLNonNull):
        outcome = await _completed(call, type_.of_type, value, field)
        if outcome.value is None:
            return _Outcome(errors=outcome.errors or field.failed().errors, spreads=True)
        return outcome
    if value is None:
        return _Outcome()
    if isinstance(type_, GraphQLList):
        return await _list(call, type_.of_type, value, field)
    if is_composite_type(type_):
        return await _composite(call, type_, value, field)
    if isinstance(type_, GraphQLEnumType) and not (isinstance(value, str) and value in type_.values):
        return field.failed()
    return _Outcome(value)


async def _list(call: _Call, item_type: Any, value: Any, field: _Field) -> _Outcome:
    if not isinstance(value, list):
        # One value where a list belongs is a list of one item that failed.
        place = field._replace(path=(*field.path, 0))
        return _Outcome([None], place.failed().errors)
    composite = not isinstance(_nullable(item_type), GraphQLList) and is_composite_type(_nullable(item_type))
    complete = _composite_item if composite else _completed
    outcomes = await _all(
        (
            complete(call, item_type, item, field._replace(path=(*field.path, index)))
            for index, item in enumerate(value)
        ),
        together=composite and call.has_resolvers(get_named_type(item_type)),
    )
    errors = tuple(error for outcome in outcomes for error in outcome.errors)
    if any(outcome.spreads for outcome in outcomes):
        return _Outcome(errors=errors)
    return _Outcome([outcome.value for outcome in outcomes], errors)


def _nullable(type_: Any) -> Any:
    return type_.of_type if isinstance(type_, GraphQLNonNull) else type_


async def _composite_item(call: _Call, type_: Any, value: Any, field: _Field) -> _Outcome:
    """A null in a list of objects is an object with nothing in it, so each of its fields is missing."""
    outcome = await _composite(call, _nullable(type_), value, field)
    return _spread(type_, outcome) if outcome.value is None else outcome


async def _composite(call: _Call, type_: Any, value: Any, field: _Field) -> _Outcome:
    if is_abstract_type(type_):
        name = value.get("__typename") if isinstance(value, dict) else None
        if name is None:
            return field.missing()
        type_, abstract = call.schema.get_type(str(name)), type_
        if not isinstance(type_, GraphQLObjectType) or not call.schema.is_sub_type(abstract, type_):
            return field.failed()
    return await _object(call, type_, field.nodes, value, field.path)


class _Refused(Exception):
    """The query does not run, and this is the reply that says why."""

    def __init__(self, messages: Iterable[str], **also: Any) -> None:
        super().__init__()
        self.reply = {"errors": [error_entry(message) for message in messages], **also}


def _read_request(req: Any) -> GraphQLBody:
    media_type = str(req.headers.get("content-type") or "").lower()
    # Only the bare type will do: the gateway refuses `application/json; charset=utf-8`.
    if media_type not in {"application/json", "application/graphql"}:
        raise UnreadableGraphQLRequest(
            "Unspecified content type, application/json is expected", reason="UnspecifiedContentType"
        )
    if not req.body:
        raise UnreadableGraphQLRequest("The query was not specified", reason="EmptyRequestBody")
    text = req.body.decode("utf-8", "replace")
    if media_type == "application/graphql":
        return GraphQLBody(text)
    try:
        return read_graphql_body(text)
    except UnreadableRequestBody as exc:
        raise UnreadableGraphQLRequest(str(exc), reason=exc.source) from exc


def _parsed(query: str | None) -> DocumentNode:
    if query is None:
        raise _Refused(["GraphQL query is missing."])
    if fault := syntax_fault(query):
        raise _Refused([f"Error parsing query: {fault}"])
    try:
        return parse(query)
    except GraphQLSyntaxError as exc:
        if not exc.message.startswith("Syntax Error: Unexpected <EOF>"):
            raise _Refused([f"Error parsing query: {exc.message.removeprefix('Syntax Error: ')}"]) from exc
        # Nothing but spaces and comments.
        return DocumentNode(definitions=())


_PLURALS = {
    OperationType.QUERY: "queries",
    OperationType.MUTATION: "mutations",
    OperationType.SUBSCRIPTION: "subscriptions",
}


def _checked(
    schema: GraphQLSchema, document: DocumentNode, given: dict[str, Any]
) -> tuple[OperationDefinitionNode, GraphQLObjectType, dict[str, Any]]:
    """The operation to run, its root type and its variables: the first one, whatever `operationName` says."""
    operations = [node for node in document.definitions if isinstance(node, OperationDefinitionNode)]
    if not operations:
        raise _Refused(["Document does not contain any operations."])
    operation = operations[0]
    root = schema.get_root_type(operation.operation)
    if root is None:
        raise _Refused([f"Schema is not configured for {_PLURALS[operation.operation]}"], data=None)
    variables, problems = variable_values(schema, operation, given)
    if problems := broken_rules(schema, document) + problems:
        raise _Refused(problems)
    return operation, root, variables


async def _reply(api: GraphQLApiConfig, req: Any, runtime: Any) -> dict[str, Any] | None:
    body = _read_request(req)
    schema, fault = load_schema(api.schema_document)
    if fault == "":
        return None
    try:
        document = _parsed(body.query)
        if fault:
            raise _Refused([fault])
        operation, root, variables = _checked(schema, document, body.variables or {})
    except _Refused as refused:
        return refused.reply
    if operation.operation is OperationType.SUBSCRIPTION:
        return _no_source_stream(operation)
    fragments = {node.name.value: node for node in document.definitions if isinstance(node, FragmentDefinitionNode)}
    call = _Call(api, schema, fragments, root.name, body.query or "", variables, req, runtime, SharedReplies())
    outcome = await _object(call, root, [operation], None)
    # What a backend refused comes before the errors that name a place in the reply.
    errors = sorted(outcome.errors, key=lambda error: "path" in error)
    return {"errors": errors, "data": outcome.value} if errors else {"data": outcome.value}


def _no_source_stream(operation: OperationDefinitionNode) -> dict[str, Any]:
    field: Any = operation.selection_set.selections[0]
    path = [field.alias.value if field.alias else field.name.value]
    return {
        "errors": [error_entry(f"Could not resolve source stream for field '{field.name.value}'.", path)],
        "data": None,
    }


async def execute_graphql_request(api: GraphQLApiConfig, req: Any, runtime: Any) -> httpx.Response:
    """Answer a GraphQL call. An invalid query or a failed resolver is still a 200, as on a live gateway.

    Raises `UnreadableGraphQLRequest` when the body cannot be read as a GraphQL request.
    """
    reply = await _reply(api, req, runtime)
    return httpx.Response(
        200,
        content=b"" if reply is None else reply_json(reply),
        headers={} if reply is None else {"content-type": "application/json"},
        request=httpx.Request(req.method, "http://apim.local"),
    )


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
