"""Turns what a resolver's backend answered into GraphQL values, as a live gateway does.

A field of a scalar type takes the reply's raw text. One of an object or list type parses it as JSON,
after which the values inside an object convert more freely than the items of a list.
Recorded on 2026-12-17; tests/test_live_graphql.py replays every case.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from graphql import GraphQLEnumType, GraphQLList, GraphQLNonNull, get_named_type, is_composite_type

from app.apim_expr_format import format_number
from app.newtonsoft_json import JsonCutShort, Token, parse_container

_INT32 = range(-(2**31), 2**31)
_WHOLE = re.compile(r"[-+]?\d+")
_DOUBLE = re.compile(r"[-+]?(\d[\d,]*\.?\d*|\.\d+)([eE][-+]?\d+)?|NaN|-?∞")


class UnusableValue(Exception):
    """The value cannot become the field's type."""


def _int_text(text: str) -> int:
    """int.Parse"""
    if not _WHOLE.fullmatch(text.strip()):
        raise UnusableValue(text)
    return _int32(int(text))


def _int32(value: int) -> int:
    if value not in _INT32:
        raise UnusableValue(value)
    return value


def _double_text(text: str) -> float:
    """double.Parse, which allows thousands separators anywhere before the point."""
    text = text.strip()
    if not _DOUBLE.fullmatch(text):
        raise UnusableValue(text)
    return float(text.replace(",", "").replace("∞", "inf"))


def _bool_text(text: str) -> bool:
    """bool.Parse"""
    words = {"true": True, "false": False}
    if text.strip().lower() not in words:
        raise UnusableValue(text)
    return words[text.strip().lower()]


_FROM_TEXT: dict[str, Callable[[str], Any]] = {"Int": _int_text, "Float": _double_text, "Boolean": _bool_text}


def _in_list(type_name: str, value: Any) -> Any:
    """An item of a list that is a whole reply."""
    if isinstance(value, str):
        return _FROM_TEXT.get(type_name, str)(value)
    if type_name == "Int":
        if isinstance(value, bool | float):
            raise UnusableValue(value)
        return _int32(value)
    if type_name == "Float":
        if isinstance(value, bool):
            raise UnusableValue(value)
        return float(value)
    if type_name == "Boolean":
        return bool(value)
    return format_number(value).lower() if isinstance(value, bool) else format_number(value)


def _in_object(type_name: str, value: Any) -> Any:
    """A value inside an object."""
    if isinstance(value, str):
        return _FROM_TEXT.get(type_name, str)(value)
    if type_name == "Int":
        # Convert.ToInt32 rounds a half to the even number, as round() does.
        return _int32(round(value))
    if type_name == "Float":
        return float(value)
    return bool(value) if type_name == "Boolean" else format_number(value)


def _scalar(type_: Any, value: Any, convert: Callable[[str, Any], Any]) -> Any:
    """An enum value and null stay as they are; their place in the reply decides what is wrong with them."""
    if value is None or isinstance(type_, GraphQLEnumType):
        return value
    if isinstance(value, dict | list):
        raise UnusableValue(type(value).__name__)
    return convert(type_.name, value)


def _converted(type_: Any, value: Any, convert: Callable[[str, Any], Any]) -> Any:
    named = get_named_type(type_)
    if value is None:
        return None
    if isinstance(type_, GraphQLList):
        if not isinstance(value, list):
            raise UnusableValue("not a list")
        return value if is_composite_type(named) else [_scalar(named, item, convert) for item in value]
    if not is_composite_type(named):
        return _scalar(named, value, convert)
    if not isinstance(value, dict):
        raise UnusableValue("not an object")
    return value


def value_in_object(type_: Any, value: Any) -> Any:
    """A field's value, from the object its parent resolved to."""
    return _converted(_nullable(type_), value, _in_object)


def value_of_reply(type_: Any, text: str) -> Any:
    """A field's value, from the text its resolver's backend answered. An empty reply is null."""
    type_ = _nullable(type_)
    if not text:
        return None
    if isinstance(type_, GraphQLList):
        return _converted(type_, _parsed(text, Token.START_ARRAY), _in_list)
    if is_composite_type(type_):
        return _parsed(text, Token.START_OBJECT)
    return text if isinstance(type_, GraphQLEnumType) else _FROM_TEXT.get(type_.name, str)(text)


def _nullable(type_: Any) -> Any:
    return type_.of_type if isinstance(type_, GraphQLNonNull) else type_


def _parsed(text: str, opening: Token) -> Any:
    try:
        return parse_container(text, opening)
    except JsonCutShort:
        # The gateway takes an object whose closing brace is missing.
        return parse_container(text + "}", opening)
