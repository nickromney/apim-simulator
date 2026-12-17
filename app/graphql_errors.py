"""GraphQL replies and errors as a live gateway words them.

Recorded on 2026-12-17 and replayed by tests/test_live_graphql.py. An error that
was not recorded keeps graphql-core's wording, with the gateway's closing sentence.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from graphql import GraphQLError

_CLOSING = " Contact the api owner for more details."
_SPEC = "http://spec.graphql.org/October2021/"


class UnreadableGraphQLRequest(Exception):
    """A request the gateway could not read as GraphQL.

    With a `reason`, on-error runs and the caller gets an empty 200. Without one, the gateway fails
    with its generic 500 and runs no policy.
    """

    def __init__(self, message: str, *, reason: str | None = None) -> None:
        super().__init__(message)
        self.reason = reason


class UnresolvedField(Exception):
    """A field with no resolver that its parent does not hold either."""


def unresolved(type_name: str, field_name: str) -> str:
    return f"Could not resolve value for path {type_name}/{field_name}."


def error_entry(message: str, path: list[str | int] | None = None) -> dict[str, Any]:
    entry: dict[str, Any] = {"message": message + _CLOSING}
    return entry if path is None else {**entry, "path": path}


def field_error(error: GraphQLError) -> dict[str, Any]:
    """An error from running a field. The gateway hides the cause, which the simulator logs."""
    path = list(error.path or [])
    if isinstance(error.original_error, UnresolvedField):
        return error_entry(str(error.original_error), path)
    field = next((step for step in reversed(path) if isinstance(step, str)), "")
    return error_entry(f"Error trying to resolve field '{field}'.", path)


def syntax_error(error: GraphQLError) -> dict[str, Any]:
    detail = error.message.removeprefix("Syntax Error: ").rstrip(".").replace("<EOF>", "EOF")
    section = "#Field" if detail.startswith("Expected Name") else ""
    return error_entry(f"Error parsing query: {detail}; for more information see {_SPEC}{section}")


_REWORDED = (
    (
        re.compile(r"Argument '\w+\.(\w+)\((\w+):\)' of type '(.+)' is required, but it was not provided\."),
        r"Argument '\2' of type '\3' is required for field '\1' but not provided.",
    ),
    (
        re.compile(r"Unknown argument '(\w+)' on field '(\w+)\.(\w+)'\."),
        r"Unknown argument '\1' on field '\3' of type '\2'.",
    ),
    (
        re.compile(r"Field '(\w+)' of type '(.+)' must have a selection of subfields\..*"),
        r"Field \1 of type \2 must have a sub selection",
    ),
)
_SELECTION_ON_SCALAR = re.compile(r"Field '(\w+)' must not have a selection since type '(.+)' has no subfields\.")


def validation_errors(errors: list[GraphQLError]) -> list[dict[str, Any]]:
    entries = []
    for error in errors:
        scalar = _SELECTION_ON_SCALAR.fullmatch(error.message)
        if scalar is None:
            message = error.message
            for pattern, wording in _REWORDED:
                message = pattern.sub(wording, message)
            entries.append(error_entry(message))
            continue
        field, type_name = scalar.groups()
        entries.append(error_entry(f"Field {field} of type {type_name} must not have a sub selection"))
        entries += [
            error_entry(f"Cannot query field '{name}' on type '{type_name.strip('[]!')}'.") for name in _selected(error)
        ]
    return entries


def _selected(error: GraphQLError) -> list[str]:
    """The names selected below the field an error is about."""
    selections = [selection for node in error.nodes or [] for selection in getattr(node, "selections", ())]
    return [selection.name.value for selection in selections if getattr(selection, "name", None)]


_VARIABLE_MISSING = re.compile(
    r"Variable '\$(\w+)' has invalid value: Expected a value of non-null type '.+' to be provided\."
)
_VARIABLE_WRONG_TYPE = re.compile(r"Variable '\$(\w+)' has invalid value: (\w+) cannot represent .*", re.DOTALL)


def _dotnet_type(value: Any) -> str:
    if isinstance(value, dict):
        return "System.Collections.Generic.Dictionary`2[System.String,System.Object]"
    if isinstance(value, list):
        return "System.Collections.Generic.List`1[System.Object]"
    names = {bool: "Boolean", int: "Int32", float: "Double"}
    return "System." + names.get(type(value), "String")


def variable_error(error: GraphQLError, variables: Mapping[str, Any]) -> dict[str, Any]:
    if missing := _VARIABLE_MISSING.fullmatch(error.message):
        return error_entry(f"Variable '${missing[1]}' is invalid. No value provided for a non-null variable.")
    if wrong := _VARIABLE_WRONG_TYPE.fullmatch(error.message):
        given = _dotnet_type(variables.get(wrong[1]))
        return error_entry(f"Variable '${wrong[1]}' is invalid. Unable to convert '{given}' to '{wrong[2]}'")
    return error_entry(error.message)


_STRING = re.compile(r'"(?:[^"\\]|\\.)*"')
_ESCAPED = re.compile(r"\\u([0-9a-f]{4})|(\\[^\"u])|\\(\")|([<>&'+`\x7f])")


def _escape(match: re.Match[str]) -> str:
    code, kept, quote, character = match.groups()
    if kept:
        return kept
    return f"\\u{code.upper()}" if code else f"\\u{ord(quote or character):04X}"


def reply_json(reply: dict[str, Any]) -> bytes:
    """Indented, with quotes, HTML characters and non-ASCII text escaped, as the gateway writes it."""
    text = json.dumps(reply, indent=2)
    return _STRING.sub(lambda s: '"' + _ESCAPED.sub(_escape, s.group()[1:-1]) + '"', text).encode()
