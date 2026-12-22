"""What a resolver's policy may hold, and the gateway's words when it holds something else.

A live service refused these when the resolver was saved (2026-12-17, tests/test_live_graphql.py):
an `http-request` takes a fixed sequence, and neither it nor `http-response` takes most policies.
"""

from __future__ import annotations

import re
from typing import Any, NamedTuple
from xml.etree.ElementTree import Element

from defusedxml.ElementTree import ParseError

from app.policy_rawxml import parse_policy_xml

_METHODS = ("GET", "POST", "PUT", "DELETE", "PATCH")
_NEED_BODY = ("POST", "PUT", "PATCH")


class _Step(NamedTuple):
    """One place in a sequence: the elements that may stand there."""

    names: tuple[str, ...]
    required: bool = False
    repeats: bool = False


_SEQUENCES: dict[str, tuple[_Step, ...]] = {
    "http-data-source": (_Step(("http-request",), required=True), _Step(("backend",)), _Step(("http-response",))),
    "http-request": (
        _Step(("get-authorization-context",)),
        _Step(("set-backend-service",)),
        _Step(("set-method",), required=True),
        _Step(("set-url",), required=True),
        _Step(("include-fragment", "set-header"), repeats=True),
        _Step(("set-body",)),
        _Step(("authentication-certificate",)),
    ),
    "backend": (_Step(("forward-request",)),),
    "http-response": (
        _Step(
            ("set-body", "json-to-xml", "xml-to-json", "find-and-replace", "publish-event", "include-fragment"),
            repeats=True,
        ),
    ),
}


def _open_steps(steps: tuple[_Step, ...], at: int) -> list[int]:
    """The places the next element may take: from `at` up to the first one that must be filled."""
    open_steps = []
    for index in range(at, len(steps)):
        open_steps.append(index)
        if steps[index].required:
            break
    return open_steps


def _possible(steps: tuple[_Step, ...], at: int) -> str:
    names = [name for index in _open_steps(steps, at) for name in steps[index].names]
    return f" List of possible elements expected: '{', '.join(names)}'." if names else ""


def _sequence_error(element: Element) -> str | None:
    steps, at = _SEQUENCES[element.tag], 0
    for child in element:
        place = next((index for index in _open_steps(steps, at) if child.tag in steps[index].names), None)
        if place is None:
            return f"The element '{element.tag}' has invalid child element '{child.tag}'.{_possible(steps, at)}"
        at = place if steps[place].repeats else place + 1
    if any(step.required for step in steps[at:]):
        return f"The element '{element.tag}' has incomplete content.{_possible(steps, at)}"
    return None


def _request_error(request: Element) -> str | None:
    method, url = request.findtext("set-method") or "", (request.findtext("set-url") or "").strip()
    if method not in _METHODS:
        return f"The 'set-method' element is invalid - The value '{method}' is not within allowed values range."
    if not url:
        return "The set-url field is required."
    if not re.match(r"https?://[^/]|.*@[({]", url, re.IGNORECASE | re.DOTALL):
        return "Value is not a valid absolute URL."
    if method in _NEED_BODY and request.find("set-body") is None:
        return f"set-body is required for HTTP {method} operation"
    return None


def _element_error(element: Any) -> str | None:
    if problem := _sequence_error(element):
        return problem
    if element.attrib:
        return f"The '{next(iter(element.attrib))}' attribute is not declared."
    return None


def resolver_root(xml: str) -> Any:
    """The parsed `http-data-source`, or a ValueError that says why the service would not save it."""
    try:
        root = parse_policy_xml(xml)
    except ParseError as exc:
        raise ValueError("Invalid resolver policy XML") from exc
    if root.tag != "http-data-source":
        raise ValueError("Resolver policy must have an http-data-source root")
    for element in (root, *root):
        if problem := _element_error(element):
            raise ValueError(f"Error in element 'http-data-source': {problem}")
    if root.find("backend") is not None and (root.find("http-response") is None or len(root.find("backend")) == 0):
        # Azure answers a bare 500 here. Its schema wants a forward-request, and an http-response after it.
        raise ValueError(
            "Error in element 'http-data-source': a backend needs a forward-request, and an http-response after it."
        )
    if problem := _request_error(root.find("http-request")):
        raise ValueError(f"Error in element 'http-data-source': {problem}")
    return root
