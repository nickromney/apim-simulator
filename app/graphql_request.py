"""Reads the body of a GraphQL request into its query and variables, as a live gateway does.

The gateway reads the body twice: first for names used twice, then into its request type.
Recorded on 2026-12-17; tests/test_live_graphql.py replays every case.
"""

from __future__ import annotations

from typing import Any, NamedTuple

from app.apim_expr_format import format_number
from app.newtonsoft_json import JsonFault, JsonReader, Token, read_value

_REQUEST = "Microsoft.WindowsAzure.ApiManagement.Proxy.Gateway.Graphql.Models.GraphQLEntities.GraphQLRequest"
_VARIABLES = "System.Collections.Generic.Dictionary`2[System.String,System.Object]"


class UnreadableRequestBody(Exception):
    """The body is not a GraphQL request. `source` is what context.LastError.Reason names."""

    def __init__(self, source: str, message: str) -> None:
        super().__init__(message)
        self.source = source


class GraphQLBody(NamedTuple):
    query: str | None = None
    variables: dict[str, Any] | None = None


def read_graphql_body(text: str) -> GraphQLBody:
    text = text.removeprefix("﻿")
    try:
        _refuse_names_used_twice(JsonReader(text))
        return _read_request(JsonReader(text))
    except JsonFault as fault:
        raise UnreadableRequestBody("Newtonsoft.Json", str(fault)) from None


def _refuse_names_used_twice(reader: JsonReader) -> None:
    """Reads the whole request object, whose own names must differ by more than case."""
    names: set[str] = set()
    while reader.read():
        if not reader.scopes and reader.token is Token.END_OBJECT:
            # What follows the request is never read.
            return
        if reader.token is Token.NAME and len(reader.scopes) == 1:
            if reader.value.lower() in names:
                raise UnreadableRequestBody(
                    "Gateway.Graphql", "Duplicate case-insensitive JSON property detected in the request body."
                )
            names.add(reader.value.lower())


def _read_request(reader: JsonReader) -> GraphQLBody:
    reader.read_content()
    if reader.token is not Token.START_OBJECT:
        _refuse_value(reader, _REQUEST)
        return GraphQLBody()
    if not reader.read_content():
        raise reader.fault("Unexpected end when reading JSON.")
    body, more = GraphQLBody(), True
    while more and reader.token is Token.NAME:
        body = _read_member(reader, body)
        more = reader.read_content()
    if not more:
        raise reader.fault("Unexpected end when deserializing object.")
    return body


def _read_member(reader: JsonReader, body: GraphQLBody) -> GraphQLBody:
    name = reader.value.lower()
    if name == "query":
        query = reader.read_text()
        _must_have_read(reader, "query")
        return body._replace(query=query)
    if name == "variables":
        reader.read_content()
        _must_have_read(reader, "variables")
        return body._replace(variables=_read_variables(reader))
    # operationName is not read either: the gateway runs the first operation whatever it says.
    reader.skip()
    return body


def _must_have_read(reader: JsonReader, name: str) -> None:
    if reader.token in (Token.NAME, Token.NONE):
        raise reader.fault(f"Unexpected end when setting {name}'s value.")


def _refuse_value(reader: JsonReader, wanted: str) -> None:
    """Anything but nothing: null, undefined and the empty string are all no value."""
    if reader.token is Token.START_ARRAY:
        raise reader.fault(_array_refused(wanted))
    if reader.token is Token.UNDEFINED or reader.value in (None, ""):
        return
    raise reader.fault(f"Error converting value {_shown(reader.value)} to type '{wanted}'.")


def _shown(value: Any) -> str:
    if isinstance(value, str):
        return f'"{value}"'
    return {float("inf"): "∞", float("-inf"): "-∞"}.get(value) or format_number(value)


def _array_refused(wanted: str) -> str:
    return (
        f"Cannot deserialize the current JSON array (e.g. [1,2,3]) into type '{wanted}' because the type requires a"
        ' JSON object (e.g. {"name":"value"}) to deserialize correctly.\r\nTo fix this error either change the JSON'
        ' to a JSON object (e.g. {"name":"value"}) or change the deserialized type to an array or a type that'
        " implements a collection interface (e.g. ICollection, IList) like List<T> that can be deserialized from a"
        " JSON array. JsonArrayAttribute can also be added to the type to force it to deserialize from a JSON array."
        "\r\n"
    )


def _read_variables(reader: JsonReader) -> dict[str, Any] | None:
    if reader.token is not Token.START_OBJECT:
        _refuse_value(reader, _VARIABLES)
        return None
    if not reader.read_content():
        raise reader.fault("Unexpected end when reading JSON.")
    variables, more = {}, True
    while more and reader.token is Token.NAME:
        name = reader.value
        if not reader.read_content():
            raise reader.fault("Unexpected end when deserializing object.")
        variables[name] = read_value(reader)
        more = reader.read_content()
    if not more:
        raise reader.fault("Unexpected end when deserializing object.")
    return variables
