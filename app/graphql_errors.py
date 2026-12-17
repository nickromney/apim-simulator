"""GraphQL replies and errors as a live gateway writes them.

Recorded on 2026-12-17 and replayed by tests/test_live_graphql.py.
"""

from __future__ import annotations

import json
import math
import re
from typing import Any

from app.apim_expr_format import format_double

_CLOSING = " Contact the api owner for more details."


class UnreadableGraphQLRequest(Exception):
    """A request the gateway could not read as GraphQL, or a reply it could not write.

    on-error runs, and unless it answers otherwise the caller gets an empty reply with this status.
    """

    def __init__(self, message: str, *, reason: str, status_code: int = 200) -> None:
        super().__init__(message)
        self.reason = reason
        self.status_code = status_code


def error_entry(message: str, path: list[str | int] | None = None) -> dict[str, Any]:
    entry: dict[str, Any] = {"message": message + _CLOSING}
    return entry if path is None else {**entry, "path": path}


_ESCAPED = re.compile(r"\\u([0-9a-f]{4})|(\\[^\"u])|\\(\")|([<>&'+`\x7f])")


def _escape(match: re.Match[str]) -> str:
    code, kept, quote, character = match.groups()
    if kept:
        return kept
    return f"\\u{code.upper()}" if code else f"\\u{ord(quote or character):04X}"


def _text(value: str) -> str:
    return '"' + _ESCAPED.sub(_escape, json.dumps(value)[1:-1]) + '"'


def _number(value: float) -> str:
    if not math.isfinite(value):
        raise UnreadableGraphQLRequest(
            ".NET number values such as positive and negative infinity cannot be written as valid JSON. To make it"
            " work when using 'JsonSerializer', consider specifying 'JsonNumberHandling.AllowNamedFloatingPointLiterals'"
            " (see https://learn.microsoft.com/dotnet/api/system.text.json.serialization.jsonnumberhandling).",
            reason="GatewayFailure",
            status_code=500,
        )
    return format_double(value, 17)


def _written(value: Any, margin: str) -> str:
    inner = margin + "  "
    if isinstance(value, dict | list) and value:
        named = isinstance(value, dict)
        items = (
            [f"{_text(name)}: {_written(item, inner)}" for name, item in value.items()]
            if named
            else [_written(item, inner) for item in value]
        )
        opening, closing = "{}" if named else "[]"
        return opening + "".join(f"\n{inner}{item}," for item in items)[:-1] + f"\n{margin}{closing}"
    if isinstance(value, str):
        return _text(value)
    return _number(value) if isinstance(value, float) else json.dumps(value)


def reply_json(reply: dict[str, Any]) -> bytes:
    """Indented, with quotes, HTML characters and non-ASCII text escaped, and numbers as .NET writes them."""
    return _written(reply, "").encode()
