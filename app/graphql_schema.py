"""Loads a GraphQL API's schema as a live gateway takes it, faults included.

The service saves a schema it cannot use and only the calls fail, in one of three ways, recorded on
2026-12-17 (tests/test_live_graphql.py).
"""

from __future__ import annotations

import re
from functools import lru_cache
from typing import NamedTuple

from graphql import (
    DocumentNode,
    GraphQLError,
    GraphQLSchema,
    GraphQLSyntaxError,
    build_ast_schema,
    parse,
    validate_schema,
)
from graphql.validation.validate import validate_sdl

from app.graphql_introspection import gateway_schema


class LoadedSchema(NamedTuple):
    schema: GraphQLSchema
    # Why no query can run: the message the caller gets, or "" for a reply with nothing in it.
    fault: str | None = None


# What the gateway finds only when it runs a query. It stops at any other fault before that.
_FOUND_LATE = re.compile(r"Unknown type |Interface field ")
_NO_QUERY_TYPE = "Query root type must be provided."


def parsed_schema(text: str) -> DocumentNode | None:
    """The schema's definitions, or None when the text cannot be parsed. An empty text is an empty schema."""
    if not text.strip():
        return DocumentNode(definitions=())
    try:
        return parse(text)
    except GraphQLSyntaxError:
        return None


@lru_cache(maxsize=64)
def load_schema(text: str) -> LoadedSchema:
    document = parsed_schema(text)
    if document is None:
        return LoadedSchema(GraphQLSchema())
    problems = [error.message for error in validate_sdl(document)]
    schema = GraphQLSchema()
    if not problems:
        try:
            schema = build_ast_schema(document, assume_valid_sdl=True)
        except (GraphQLError, TypeError, ValueError) as exc:
            problems = [str(exc)]
        else:
            problems = [error.message for error in validate_schema(schema) if error.message != _NO_QUERY_TYPE]
    if not problems:
        return LoadedSchema(gateway_schema(schema))
    late = all(_FOUND_LATE.match(problem) for problem in problems)
    return LoadedSchema(schema, "Error executing document." if late else "")
