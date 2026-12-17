"""Answers `__schema` and `__type` as a live gateway does.

The gateway describes a schema with GraphQL.NET's own types, which have fewer fields than
graphql-core's, other descriptions and only three directives. They are written out here as a schema,
so that validation and execution treat them as they treat any other type. Recorded on 2026-12-17 and
replayed by tests/test_live_graphql_resolvers.py.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from typing import Any, NamedTuple

from graphql import (
    GraphQLEnumType,
    GraphQLField,
    GraphQLInputObjectType,
    GraphQLInterfaceType,
    GraphQLList,
    GraphQLNamedType,
    GraphQLNonNull,
    GraphQLObjectType,
    GraphQLScalarType,
    GraphQLSchema,
    GraphQLUnionType,
    TypeNameMetaFieldDef,
    build_ast_schema,
    get_named_type,
    is_abstract_type,
    parse,
    specified_scalar_types,
)

from app.apim_expr_format import format_double
from app.graphql_inputs import default_node, literal_value

# graphql-core keeps names that start with `__` for its own types, so these gain them below.
_PREFIX = "Meta"
_DESCRIPTION = '''
"Directs the executor to include this field or fragment only when the 'if' argument is true."
directive @include("Included when true." if: Boolean!) on FIELD | FRAGMENT_SPREAD | INLINE_FRAGMENT
"Directs the executor to skip this field or fragment when the 'if' argument is true."
directive @skip("Skipped when true." if: Boolean!) on FIELD | FRAGMENT_SPREAD | INLINE_FRAGMENT
"Marks an element of a GraphQL schema as no longer supported."
directive @deprecated(
  """
  Explains why this element was deprecated, usually also including a suggestion for how to access supported similar data. Formatted in [Markdown](https://daringfireball.net/projects/markdown/).
  """
  reason: String = "No longer supported"
) on FIELD_DEFINITION | ENUM_VALUE

type Query { "" MetaSchema: MetaSchema "" MetaType(name: String!): MetaType }

"""
A Directive can be adjacent to many parts of the GraphQL language, a __DirectiveLocation describes one such possible adjacencies.
"""
enum MetaDirectiveLocation {
  "Location adjacent to a query operation." QUERY
  "Location adjacent to a mutation operation." MUTATION
  "Location adjacent to a subscription operation." SUBSCRIPTION
  "Location adjacent to a field." FIELD
  "Location adjacent to a fragment definition." FRAGMENT_DEFINITION
  "Location adjacent to a fragment spread." FRAGMENT_SPREAD
  "Location adjacent to an inline fragment." INLINE_FRAGMENT
  "Location adjacent to a variable definition." VARIABLE_DEFINITION
  "Location adjacent to a schema definition." SCHEMA
  "Location adjacent to a scalar definition." SCALAR
  "Location adjacent to an object type definition." OBJECT
  "Location adjacent to a field definition." FIELD_DEFINITION
  "Location adjacent to an argument definition." ARGUMENT_DEFINITION
  "Location adjacent to an interface definition." INTERFACE
  "Location adjacent to a union definition." UNION
  "Location adjacent to an enum definition" ENUM
  "Location adjacent to an enum value definition" ENUM_VALUE
  "Location adjacent to an input object type definition." INPUT_OBJECT
  "Location adjacent to an input object field definition." INPUT_FIELD_DEFINITION
}

"An enum describing what kind of type a given __Type is."
enum MetaTypeKind {
  "Indicates this type is a scalar." SCALAR
  "Indicates this type is an object. `fields` and `possibleTypes` are valid fields." OBJECT
  "Indicates this type is an interface. `fields` and `possibleTypes` are valid fields." INTERFACE
  "Indicates this type is a union. `possibleTypes` is a valid field." UNION
  "Indicates this type is an enum. `enumValues` is a valid field." ENUM
  "Indicates this type is an input object. `inputFields` is a valid field." INPUT_OBJECT
  "Indicates this type is a list. `ofType` is a valid field." LIST
  "Indicates this type is a non-null. `ofType` is a valid field." NON_NULL
}

"""
One possible value for a given Enum. Enum values are unique values, not a placeholder for a string or numeric value. However an Enum value is returned in a JSON response as a string.
"""
type MetaEnumValue { name: String! description: String isDeprecated: Boolean! deprecationReason: String }

"""
A Directive provides a way to describe alternate runtime execution and type validation behavior in a GraphQL document.

In some cases, you need to provide options to alter GraphQL's execution behavior in ways field arguments will not suffice, such as conditionally including or skipping a field. Directives provide this by describing additional information to the executor.
"""
type MetaDirective {
  name: String!
  description: String
  locations: [MetaDirectiveLocation!]!
  args: [MetaInputValue!]!
  onOperation: Boolean! @deprecated(reason: "Use 'locations'.")
  onFragment: Boolean! @deprecated(reason: "Use 'locations'.")
  onField: Boolean! @deprecated(reason: "Use 'locations'.")
}

"""
Arguments provided to Fields or Directives and the input fields of an InputObject are represented as Input Values which describe their type and optionally a default value.
"""
type MetaInputValue {
  name: String!
  description: String
  type: MetaType!
  "A GraphQL-formatted string representing the default value for this input value."
  defaultValue: String
}

"""
The fundamental unit of any GraphQL Schema is the type. There are many kinds of types in GraphQL as represented by the `__TypeKind` enum.

Depending on the kind of a type, certain fields describe information about that type. Scalar types provide no information beyond a name and description, while Enum types provide their values. Object and Interface types provide the fields they describe. Abstract types, Union and Interface, provide the Object types possible at runtime. List and NonNull types compose other types.
"""
type MetaType {
  kind: MetaTypeKind!
  name: String
  description: String
  fields(includeDeprecated: Boolean = false): [MetaField!]
  interfaces: [MetaType!]
  possibleTypes: [MetaType!]
  enumValues(includeDeprecated: Boolean = false): [MetaEnumValue!]
  inputFields: [MetaInputValue!]
  ofType: MetaType
}

"""
Object and Interface types are described by a list of Fields, each of which has a name, potentially a list of arguments, and a return type.
"""
type MetaField {
  name: String!
  description: String
  args: [MetaInputValue!]!
  type: MetaType!
  isDeprecated: Boolean!
  deprecationReason: String
}

"""
A GraphQL Schema defines the capabilities of a GraphQL server. It exposes all available types and directives on the server, as well as the entry points for query, mutation, and subscription operations.
"""
type MetaSchema {
  description: String
  "A list of all types supported by this server." types: [MetaType!]!
  "The type that query operations will be rooted at." queryType: MetaType!
  "If this server supports mutation, the type that mutation operations will be rooted at." mutationType: MetaType
  """
  If this server supports subscription, the type that subscription operations will be rooted at.
  """
  subscriptionType: MetaType
  "A list of all directives supported by this server." directives: [MetaDirective!]!
}
'''
_META = build_ast_schema(parse(_DESCRIPTION), assume_valid_sdl=True)
_META_TYPES = {f"__{name.removeprefix(_PREFIX)}": _META.type_map[name] for name in _META.type_map if _PREFIX in name}
for _name, _type in _META_TYPES.items():
    _type.name = _name
_DIRECTIVES = list(_META.directives[:3])
_ENTRIES = {
    f"__{name.removeprefix(_PREFIX).lower()}": field
    for name, field in (_META.query_type.fields if _META.query_type else {}).items()
}
# The order the gateway lists its own types in.
_LISTED = {
    **{name: _META_TYPES[name] for name in ("__DirectiveLocation", "__TypeKind", "__EnumValue")},
    **{name: specified_scalar_types[name] for name in ("String", "Boolean")},
    **{name: _META_TYPES[name] for name in ("__Directive", "__InputValue", "__Type", "__Field", "__Schema")},
}


class GatewaySchema(GraphQLSchema):
    """A schema that describes itself in the gateway's types."""

    def get_field(self, parent_type: Any, field_name: str) -> GraphQLField | None:
        if field_name in _ENTRIES:
            return _ENTRIES[field_name] if parent_type is self.query_type else None
        if field_name == "__typename":
            return TypeNameMetaFieldDef
        return getattr(parent_type, "fields", {}).get(field_name)


def gateway_schema(schema: GraphQLSchema) -> GatewaySchema:
    """The same schema, with its types in the gateway's order: enums, scalars, its own, the rest, then `Int` and such."""
    made = GatewaySchema(**schema.to_kwargs() | {"assume_valid": True})
    named = {node.name.value: made.type_map[node.name.value] for node in _definitions(schema)}
    enums = {name: type_ for name, type_ in named.items() if isinstance(type_, GraphQLEnumType)}
    scalars = {name: type_ for name, type_ in named.items() if isinstance(type_, GraphQLScalarType)}
    used = {type_.name: type_ for source in named.values() for type_ in _built_in_uses(source)}
    made.type_map = enums | scalars | _LISTED | named | used
    return made


def _definitions(schema: GraphQLSchema) -> Iterator[Any]:
    nodes = [type_.ast_node for type_ in schema.type_map.values() if type_.ast_node is not None]
    return iter(sorted(nodes, key=lambda node: node.loc.start if node.loc else 0))


def _built_in_uses(type_: GraphQLNamedType) -> Iterator[GraphQLNamedType]:
    for field in getattr(type_, "fields", {}).values():
        for used in (field.type, *(argument.type for argument in getattr(field, "args", {}).values())):
            named = get_named_type(used)
            if named.name in specified_scalar_types:
                yield named


class _Named(NamedTuple):
    """A field, argument, input field or enum value, which graphql-core keeps under its name."""

    name: str
    item: Any


def _printed_default(value: _Named) -> str | None:
    node = default_node(value.item)
    return None if node is None else _printed(value.item.type, literal_value(value.item.type, node, {}))


def _printed(type_: Any, value: Any) -> str | None:
    type_ = type_.of_type if isinstance(type_, GraphQLNonNull) else type_
    if value is None:
        return None
    if isinstance(value, list):
        return f"[{', '.join(_printed(type_.of_type, item) or 'null' for item in value)}]"
    if isinstance(value, dict):
        # The gateway leaves the fields of an object out.
        return "{}"
    if isinstance(value, float):
        return format_double(value, 17)
    return str(value) if isinstance(type_, GraphQLEnumType) else json.dumps(value, ensure_ascii=False)


_KINDS: dict[type, str] = {
    GraphQLNonNull: "NON_NULL",
    GraphQLList: "LIST",
    GraphQLObjectType: "OBJECT",
    GraphQLInterfaceType: "INTERFACE",
    GraphQLUnionType: "UNION",
    GraphQLEnumType: "ENUM",
    GraphQLInputObjectType: "INPUT_OBJECT",
    GraphQLScalarType: "SCALAR",
}


def _members(kinds: Any, attribute: str) -> Callable[..., list[_Named] | None]:
    """The fields or values a type of these kinds has, without the deprecated ones unless they are asked for."""

    def read(_schema: Any, type_: Any, arguments: dict[str, Any]) -> list[_Named] | None:
        if not isinstance(type_, kinds):
            return None
        every = arguments.get("includeDeprecated", True)
        members = [_Named(name, item) for name, item in getattr(type_, attribute).items()]
        return [member for member in members if every or member.item.deprecation_reason is None]

    return read


def _possible_types(schema: GraphQLSchema, type_: Any, _arguments: Any) -> list[Any] | None:
    return list(schema.get_possible_types(type_)) if is_abstract_type(type_) else None


def _described(_schema: Any, type_: Any, _arguments: Any) -> str | None:
    """The gateway describes no scalar, not even one the schema does."""
    return None if isinstance(type_, GraphQLScalarType) else getattr(type_, "description", None)


def _found(schema: GraphQLSchema, _source: Any, arguments: dict[str, Any]) -> Any:
    if not arguments["name"]:
        raise ValueError("a type needs a name")
    return schema.type_map.get(arguments["name"])


def _of_item(name: str) -> Callable[..., Any]:
    return lambda _schema, named, _arguments: getattr(named.item, name)


def _of_source(name: str) -> Callable[..., Any]:
    return lambda _schema, source, _arguments: getattr(source, name, None)


def _arguments_of(_schema: Any, source: Any, _arguments: Any) -> list[_Named]:
    owner = source.item if isinstance(source, _Named) else source
    return [_Named(name, item) for name, item in owner.args.items()]


def _used_on(*places: str) -> Callable[..., bool]:
    return lambda _schema, directive, _arguments: any(place.name in places for place in directive.locations)


_DEPRECATION = {
    "isDeprecated": lambda _schema, named, _arguments: named.item.deprecation_reason is not None,
    "deprecationReason": _of_item("deprecation_reason"),
}
_NAMED: dict[str, Callable[..., Any]] = {"name": _of_source("name"), "description": _of_item("description")}
# How each field of the gateway's own types is read: (schema, object, arguments) -> value.
_READERS: dict[str, dict[str, Callable[..., Any]]] = {
    "__Schema": {
        "description": lambda *_: None,
        "types": lambda schema, *_: list(schema.type_map.values()),
        "queryType": lambda schema, *_: schema.query_type,
        "mutationType": lambda schema, *_: schema.mutation_type,
        "subscriptionType": lambda schema, *_: schema.subscription_type,
        "directives": lambda *_: _DIRECTIVES,
    },
    "__Type": {
        "kind": lambda _schema, type_, _arguments: _KINDS[type(type_)],
        "name": _of_source("name"),
        "description": _described,
        "fields": _members((GraphQLObjectType, GraphQLInterfaceType), "fields"),
        "interfaces": lambda _schema, type_, _arguments: (
            list(type_.interfaces) if isinstance(type_, GraphQLObjectType) else None
        ),
        "possibleTypes": _possible_types,
        "enumValues": _members(GraphQLEnumType, "values"),
        "inputFields": _members(GraphQLInputObjectType, "fields"),
        "ofType": _of_source("of_type"),
    },
    "__Field": {**_NAMED, **_DEPRECATION, "args": _arguments_of, "type": _of_item("type")},
    "__InputValue": {
        **_NAMED,
        "type": _of_item("type"),
        "defaultValue": lambda _schema, named, _arguments: _printed_default(named),
    },
    "__EnumValue": {**_NAMED, **_DEPRECATION},
    "__Directive": {
        "name": _of_source("name"),
        "description": _of_source("description"),
        "locations": lambda _schema, directive, _arguments: [place.name for place in directive.locations],
        "args": _arguments_of,
        "onOperation": _used_on("QUERY", "MUTATION", "SUBSCRIPTION"),
        "onFragment": _used_on("FRAGMENT_SPREAD", "INLINE_FRAGMENT", "FRAGMENT_DEFINITION"),
        "onField": _used_on("FIELD"),
    },
}
_ENTRY_READERS: dict[str, Callable[..., Any]] = {"__schema": lambda schema, *_: schema, "__type": _found}


def described(parent_type: GraphQLNamedType, field_name: str) -> Callable[..., Any] | None:
    """How to read a field that describes the schema, or None for a field of the schema itself."""
    return _ENTRY_READERS.get(field_name) or _READERS.get(parent_type.name, {}).get(field_name)
