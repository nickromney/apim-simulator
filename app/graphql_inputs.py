"""Turns a GraphQL call's variables and arguments into values, as a live gateway does.

Recorded on 2026-12-17; tests/test_live_graphql.py replays every case.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from graphql import (
    FieldNode,
    GraphQLEnumType,
    GraphQLField,
    GraphQLInputObjectType,
    GraphQLList,
    GraphQLNonNull,
    GraphQLSchema,
    OperationDefinitionNode,
    VariableDefinitionNode,
    is_input_type,
    type_from_ast,
)

from app.apim_expr_format import format_number
from app.graphql_rules import literal_errors

_INT32 = range(-(2**31), 2**31)


class InvalidVariable(Exception):
    def __init__(self, path: str, problem: str) -> None:
        super().__init__(f"Variable '${path}' is invalid. {problem}")


class UnsupportedLiteral(Exception):
    """A value the gateway cannot pass on: an object, list, enum value or large number for a custom scalar."""


def _is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _is_whole(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


# What each built-in scalar takes from a variable. A scalar the schema defines takes anything.
_TAKES = {
    "Int": lambda value: _is_whole(value) and value in _INT32,
    "Float": _is_number,
    "String": lambda value: isinstance(value, str),
    "Boolean": lambda value: isinstance(value, bool),
    "ID": lambda value: isinstance(value, str) or _is_whole(value),
}


def _net_text(value: Any) -> str:
    """The value's .NET ToString()."""
    if isinstance(value, dict):
        return "System.Collections.Generic.Dictionary`2[System.String,System.Object]"
    if isinstance(value, list):
        return "System.Collections.Generic.List`1[System.Object]"
    return value if isinstance(value, str) else format_number(value)


def _variable_object(type_: GraphQLInputObjectType, value: Any, path: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise InvalidVariable(
            path,
            f"Unable to parse input as a '{type_.name}' type. Did you provide a List or Scalar value accidentally?",
        )
    values: dict[str, Any] = {}
    for name, field in type_.fields.items():
        if name in value:
            values[name] = _variable_value(field.type, value[name], f"{path}.{name}")
        elif (default := default_node(field)) is not None:
            values[name] = literal_value(field.type, default, {})
        elif isinstance(field.type, GraphQLNonNull):
            raise InvalidVariable(f"{path}.{name}", "No value provided for a non-null variable.")
    if unknown := [f"'{name}'" for name in value if name not in type_.fields]:
        raise InvalidVariable(path, f"Unrecognized input fields {', '.join(unknown)} for type '{type_.name}'.")
    return values


def _variable_value(type_: Any, value: Any, path: str) -> Any:
    if isinstance(type_, GraphQLNonNull):
        if value is None:
            raise InvalidVariable(path, "Received a null input for a non-null variable.")
        return _variable_value(type_.of_type, value, path)
    if value is None:
        return None
    if isinstance(type_, GraphQLList):
        if not isinstance(value, list):
            return [_variable_value(type_.of_type, value, path)]
        return [_variable_value(type_.of_type, item, f"{path}[{index}]") for index, item in enumerate(value)]
    if isinstance(type_, GraphQLInputObjectType):
        return _variable_object(type_, value, path)
    return _variable_scalar(type_, value, path)


def _variable_scalar(type_: Any, value: Any, path: str) -> Any:
    if isinstance(type_, GraphQLEnumType):
        taken = isinstance(value, str) and value in type_.values
    else:
        taken = type_.name not in _TAKES or _TAKES[type_.name](value)
    if not taken:
        raise InvalidVariable(path, f"Unable to convert '{_net_text(value)}' to '{type_.name}'")
    return float(value) if type_.name == "Float" else value


def _variable(schema: GraphQLSchema, definition: VariableDefinitionNode, given: Mapping[str, Any]) -> Any:
    name, type_ = definition.variable.name.value, type_from_ast(schema, definition.type)
    if type_ is not None and not is_input_type(type_):
        # A rule has already refused it.
        return None
    if type_ is None:
        raise InvalidVariable(name, f"Variable has unknown type '{_type_name(definition.type)}'")
    if name in given:
        return _variable_value(type_, given[name], name)
    if definition.default_value is not None:
        if definition.default_value.kind != "null_value" and literal_errors(type_, definition.default_value):
            raise InvalidVariable(name, "Error coercing default value.")
        return literal_value(type_, definition.default_value, {})
    if isinstance(type_, GraphQLNonNull):
        raise InvalidVariable(name, "No value provided for a non-null variable.")
    return None


def _type_name(node: Any) -> str:
    while hasattr(node, "type"):
        node = node.type
    return node.name.value


def variable_values(
    schema: GraphQLSchema, operation: OperationDefinitionNode, given: Mapping[str, Any]
) -> tuple[dict[str, Any], list[str]]:
    """The operation's variables, and what is wrong with them. A variable it does not declare is dropped."""
    values: dict[str, Any] = {}
    problems: list[str] = []
    for definition in operation.variable_definitions or ():
        try:
            values[definition.variable.name.value] = _variable(schema, definition, given)
        except InvalidVariable as problem:
            problems.append(str(problem))
    return values, problems


def default_node(definition: Any) -> Any:
    """The default an argument or input field was written with, if any."""
    return getattr(definition.ast_node, "default_value", None)


def literal_value(type_: Any, node: Any, variables: Mapping[str, Any]) -> Any:
    """A value written in the query or the schema. An absent variable is null."""
    if isinstance(type_, GraphQLNonNull):
        return literal_value(type_.of_type, node, variables)
    if node.kind == "variable":
        return variables.get(node.name.value)
    if node.kind == "null_value":
        return None
    if isinstance(type_, GraphQLList):
        items = node.values if node.kind == "list_value" else [node]
        return [literal_value(type_.of_type, item, variables) for item in items]
    if isinstance(type_, GraphQLInputObjectType):
        return _literal_object(type_, node, variables)
    return node.value if isinstance(type_, GraphQLEnumType) else _literal_scalar(type_.name, node)


def _literal_object(type_: GraphQLInputObjectType, node: Any, variables: Mapping[str, Any]) -> dict[str, Any]:
    given = {field.name.value: field.value for field in node.fields}
    written = {name: given.get(name) or default_node(field) for name, field in type_.fields.items()}
    return {
        name: literal_value(type_.fields[name].type, value, variables)
        for name, value in written.items()
        if value is not None
    }


def _literal_scalar(type_name: str, node: Any) -> Any:
    if node.kind == "int_value":
        whole = int(node.value)
        if type_name not in _TAKES and whole not in _INT32:
            raise UnsupportedLiteral(node.value)
        # -0 is written as a whole number, and only a float keeps its sign.
        return float(node.value) if type_name == "Float" else whole
    if node.kind == "float_value":
        return float(node.value)
    if node.kind in {"string_value", "boolean_value"}:
        return node.value
    raise UnsupportedLiteral(node.kind)


def argument_values(definition: GraphQLField, node: FieldNode, variables: Mapping[str, Any]) -> dict[str, Any] | None:
    """Every argument the field declares, or None when it declares none.

    One that is left out, or given a variable that is absent or null, takes its default, else null.
    """
    if not definition.args:
        return None
    given = {argument.name.value: argument.value for argument in node.arguments or ()}
    return {name: _argument(argument, given.get(name), variables) for name, argument in definition.args.items()}


def _argument(definition: Any, node: Any, variables: Mapping[str, Any]) -> Any:
    left_out = node is None or (node.kind == "variable" and variables.get(node.name.value) is None)
    value = default_node(definition) if left_out else node
    return None if value is None else literal_value(definition.type, value, variables)
