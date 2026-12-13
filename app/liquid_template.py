"""The Liquid templates of `set-body template="liquid"`, as a live gateway rendered them.

https://learn.microsoft.com/en-us/azure/api-management/set-body-policy#using-liquid-templates-with-set-body
What a live gateway did on 2026-12-11:

- `body` is the message body parsed as JSON when the Content-Type names JSON,
  or as XML when it names XML (the root element is the first key, so
  `body.r.a` reads `<r><a>`). Any other body, or none, leaves `body` empty.
- `context` offers Request and Response; `context.Api.Name` and
  `context.Operation.Name` rendered empty.
- A missing value renders empty, and filters (`| upcase`, `| plus: 1`, an
  unknown one) were ignored without error.
- `if`/`elsif`/`else`, `unless` and `for` (with `forloop`) worked; an `if`
  with no condition or a tag Liquid does not have was refused at save with
  "Liquid template in policy is invalid."
"""

from __future__ import annotations

import io
import json
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any
from xml.etree.ElementTree import Element

from defusedxml.ElementTree import ParseError
from defusedxml.ElementTree import parse as parse_xml

INVALID = "Error in element 'set-body': Liquid template in policy is invalid."

_TOKEN = re.compile(r"(\{\{-?.*?-?\}\}|\{%-?.*?-?%\})", re.S)
_LITERAL_STRING = re.compile(r"""^(?:"([^"]*)"|'([^']*)')$""")
_NUMBER = re.compile(r"^-?\d+(?:\.\d+)?$")
_PATH = re.compile(r"^[A-Za-z_][\w-]*(?:\.[\w-]+|\[\d+\])*$")
_COMPARISON = re.compile(r"^(.+?)\s*(==|!=|<>|>=|<=|>|<|\bcontains\b)\s*(.+)$")


class LiquidError(ValueError):
    """The template is not one a live gateway accepted."""


@dataclass
class _Text:
    text: str


@dataclass
class _Output:
    path: str


@dataclass
class _If:
    # (condition, body) pairs; a None condition is the else branch.
    branches: list[tuple[str | None, list[Any]]]
    negate_first: bool = False


@dataclass
class _For:
    name: str
    path: str
    body: list[Any] = field(default_factory=list)


_BLOCK_ENDS = {"if": "endif", "unless": "endunless", "for": "endfor", "comment": "endcomment", "raw": "endraw"}


def _tokens(template: str) -> Iterator[tuple[str, str]]:
    """("text"|"output"|"tag", content), with `{%-`/`-%}` trimming the whitespace next to them."""
    parts = _TOKEN.split(template)
    trim_next = False
    for index, part in enumerate(parts):
        if index % 2 == 0:
            text = part.lstrip() if trim_next else part
            following = parts[index + 1] if index + 1 < len(parts) else ""
            if following.startswith(("{{-", "{%-")):
                text = text.rstrip()
            if text:
                yield "text", text
            continue
        trim_next = part.endswith(("-}}", "-%}"))
        inner = part[2:-2].strip("-").strip()
        yield ("output" if part.startswith("{{") else "tag"), inner


def parse(template: str) -> list[Any]:
    """The template as nodes; raises LiquidError for what a live service refused at save."""
    stream = list(_tokens(template))
    nodes, index, closer = _parse_block(stream, 0, None)
    if closer is not None:
        raise LiquidError(INVALID)
    return nodes


def _parse_block(
    stream: list[tuple[str, str]], index: int, ends: tuple[str, ...] | None
) -> tuple[list[Any], int, str | None]:
    nodes: list[Any] = []
    while index < len(stream):
        kind, content = stream[index]
        index += 1
        if kind == "text":
            nodes.append(_Text(content))
            continue
        if kind == "output":
            nodes.append(_Output(content.split("|", 1)[0].strip()))
            continue
        word, _, rest = content.partition(" ")
        rest = rest.strip()
        if ends is not None and word in ends:
            return nodes, index - 1, word
        node, index = _parse_tag(stream, index, word, rest)
        if node is not None:
            nodes.append(node)
    if ends is not None:
        raise LiquidError(INVALID)
    return nodes, index, None


def _parse_tag(stream: list[tuple[str, str]], index: int, word: str, rest: str) -> tuple[Any, int]:
    if word in {"if", "unless"}:
        return _parse_if(stream, index, word, rest)
    if word == "for":
        match = re.fullmatch(r"([A-Za-z_]\w*)\s+in\s+(\S+)", rest)
        if match is None:
            raise LiquidError(INVALID)
        body, index, _closer = _parse_block(stream, index, ("endfor",))
        return _For(match.group(1), match.group(2), body), index + 1
    if word in {"comment", "raw"}:
        end = _BLOCK_ENDS[word]
        start = index
        while index < len(stream) and stream[index] != ("tag", end):
            index += 1
        if index >= len(stream):
            raise LiquidError(INVALID)
        raw = "" if word == "comment" else "".join(_retokenised(stream[start:index]))
        return (_Text(raw) if raw else None), index + 1
    raise LiquidError(INVALID)


def _retokenised(tokens: list[tuple[str, str]]) -> Iterator[str]:
    for kind, content in tokens:
        yield content if kind == "text" else ("{{ " + content + " }}" if kind == "output" else "{% " + content + " %}")


def _parse_if(stream: list[tuple[str, str]], index: int, word: str, condition: str) -> tuple[_If, int]:
    if not condition:
        raise LiquidError(INVALID)
    end = _BLOCK_ENDS[word]
    branches: list[tuple[str | None, list[Any]]] = []
    current: str | None = condition
    while True:
        body, index, closer = _parse_block(stream, index, ("elsif", "else", end))
        branches.append((current, body))
        _kind, content = stream[index]
        index += 1
        if closer == end:
            return _If(branches, negate_first=word == "unless"), index
        if current is None:
            raise LiquidError(INVALID)  # nothing may follow else but the end tag
        if closer == "elsif":
            current = content.partition(" ")[2].strip()
            if not current or word == "unless":
                raise LiquidError(INVALID)
        else:
            current = None


# Rendering


def render(nodes: list[Any], variables: dict[str, Any], stringify: Callable[[Any], str]) -> str:
    out: list[str] = []
    _render_into(nodes, dict(variables), stringify, out)
    return "".join(out)


def _render_into(nodes: list[Any], scope: dict[str, Any], stringify: Callable[[Any], str], out: list[str]) -> None:
    for node in nodes:
        if isinstance(node, _Text):
            out.append(node.text)
        elif isinstance(node, _Output):
            out.append(_display(_value(node.path, scope), stringify))
        elif isinstance(node, _If):
            _render_if(node, scope, stringify, out)
        elif isinstance(node, _For):
            _render_for(node, scope, stringify, out)


def _render_if(node: _If, scope: dict[str, Any], stringify: Callable[[Any], str], out: list[str]) -> None:
    for position, (condition, body) in enumerate(node.branches):
        holds = True if condition is None else _condition(condition, scope)
        if condition is not None and position == 0 and node.negate_first:
            holds = not holds
        if holds:
            _render_into(body, scope, stringify, out)
            return


def _render_for(node: _For, scope: dict[str, Any], stringify: Callable[[Any], str], out: list[str]) -> None:
    items = _value(node.path, scope)
    if isinstance(items, dict):
        items = list(items.items())
    if not isinstance(items, list):
        return
    for position, item in enumerate(items):
        inner = dict(scope)
        inner[node.name] = item
        inner["forloop"] = {
            "index": position + 1,
            "index0": position,
            "first": position == 0,
            "last": position == len(items) - 1,
            "length": len(items),
        }
        _render_into(node.body, inner, stringify, out)


def _display(value: Any, stringify: Callable[[Any], str]) -> str:
    if value is None or isinstance(value, dict):
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list):
        return "".join(_display(item, stringify) for item in value)
    return stringify(value)


def _value(expression: str, scope: dict[str, Any]) -> Any:
    expression = expression.strip()
    literal = _LITERAL_STRING.match(expression)
    if literal:
        return literal.group(1) if literal.group(1) is not None else literal.group(2)
    if _NUMBER.match(expression):
        return float(expression) if "." in expression else int(expression)
    if expression in {"true", "false"}:
        return expression == "true"
    if expression in {"nil", "null", ""}:
        return None
    if not _PATH.match(expression):
        return None
    current: Any = scope
    for part in re.findall(r"[\w-]+|\[\d+\]", expression):
        current = _member(current, part)
        if current is None:
            return None
    return current


def _member(current: Any, part: str) -> Any:
    if part.startswith("["):
        position = int(part[1:-1])
        return current[position] if isinstance(current, list) and position < len(current) else None
    if isinstance(current, dict):
        if part in current:
            return current[part]
        if part in {"size", "first", "last"}:
            return _special(current, part)
        return None
    if isinstance(current, list):
        return _special(current, part)
    if isinstance(current, str):
        return len(current) if part == "size" else None
    # An object gives up its public members only: `__dict__` and `__class__` lead
    # out of the message into Python itself. A body's own keys (the dict branch
    # above) may start with an underscore.
    if part.startswith("_"):
        return None
    value = getattr(current, part, None)
    return None if callable(value) else value


def _special(current: Any, part: str) -> Any:
    if part == "size":
        return len(current)
    if isinstance(current, list) and current and part in {"first", "last"}:
        return current[0] if part == "first" else current[-1]
    return None


def _condition(condition: str, scope: dict[str, Any]) -> bool:
    # Liquid reads and/or from the right, without precedence.
    for operator in (" or ", " and "):
        left, found, right = condition.rpartition(operator)
        if found and left:
            if operator == " or ":
                return _condition(left, scope) or _condition(right, scope)
            return _condition(left, scope) and _condition(right, scope)
    match = _COMPARISON.match(condition.strip())
    if match is None:
        value = _value(condition, scope)
        return value is not None and value is not False
    left, operator, right = _value(match.group(1), scope), match.group(2), _value(match.group(3), scope)
    if operator == "contains":
        return isinstance(left, str | list) and right is not None and right in left
    if operator in {"==", "!=", "<>"}:
        equal = left == right
        return equal if operator == "==" else not equal
    try:
        return bool({">": left > right, "<": left < right, ">=": left >= right, "<=": left <= right}[operator])
    except TypeError:
        return False


# The body a template sees


def body_value(body: bytes, content_type: str) -> Any:
    lowered = content_type.lower()
    if not body:
        return None
    if "json" in lowered:
        try:
            return json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None
    if "xml" in lowered:
        try:
            root = parse_xml(io.BytesIO(body)).getroot()
        except (ParseError, ValueError):
            return None
        return {_local(root.tag): _element_value(root)}
    return None


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _element_value(element: Element) -> Any:
    children = list(element)
    if not children:
        return element.text or ""
    value: dict[str, Any] = {}
    for child in children:
        name = _local(child.tag)
        item = _element_value(child)
        if name in value:
            existing = value[name]
            value[name] = [*existing, item] if isinstance(existing, list) else [existing, item]
        else:
            value[name] = item
    return value
