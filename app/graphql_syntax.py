"""Whether a live gateway can read a GraphQL query, and what it says when it cannot.

graphql-core parses the queries the gateway accepts. Its errors are worded differently and found in
other places, so this walks the query first, with the grammar and the messages of the parser the
gateway uses. Recorded on 2026-12-17; tests/test_live_graphql.py replays every case.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import NoReturn

_SPEC = "http://spec.graphql.org/October2021/#"
_DEFINITIONS = "query/mutation/subscription/fragment/schema/scalar/type/interface/union/enum/input/extend/directive"
_TYPE_SYSTEM = frozenset(_DEFINITIONS.split("/")[4:])
_EXTENDABLE = "schema/scalar/type/interface/union/enum/input"
_OPERATIONS = "query/mutation/subscription"
_LOCATIONS = (
    "QUERY/MUTATION/SUBSCRIPTION/FIELD/FRAGMENT_DEFINITION/FRAGMENT_SPREAD/INLINE_FRAGMENT/VARIABLE_DEFINITION/"
    "SCHEMA/SCALAR/OBJECT/FIELD_DEFINITION/ARGUMENT_DEFINITION/INTERFACE/UNION/ENUM/ENUM_VALUE/INPUT_OBJECT/"
    "INPUT_FIELD_DEFINITION"
)
# What the specification, and so a message, calls each kind of type.
_SECTIONS = {
    "schema": "Schema",
    "scalar": "ScalarType",
    "type": "ObjectType",
    "interface": "InterfaceType",
    "union": "UnionType",
    "enum": "EnumType",
    "input": "InputObjectType",
}
_IGNORED = re.compile(r"[﻿\t \n\r,]+")
_COMMENT = re.compile(r"#[^\n\r]*")
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_PUNCTUATION = frozenset([*"!$&():=@[]{|}", "..."])
_ESCAPES = frozenset('"/\\bfnrt')


class GraphQLSyntaxFault(Exception):
    """The query cannot be read."""


@dataclass(frozen=True)
class Token:
    kind: str
    value: str = ""

    def __str__(self) -> str:
        return f'{self.kind} "{self.value}"' if self.value else self.kind


END = Token("EOF")


def _shown(character: str) -> str:
    """A character as the messages quote it."""
    if not character:
        return "<EOF>"
    if character > "\uffff":
        # The gateway reads UTF-16, and half a pair cannot be shown.
        return '"\ufffd"'
    return f'"{character}"' if " " <= character != "\x7f" else f'"\\u{ord(character):04X}"'


class _Lexer:
    def __init__(self, text: str) -> None:
        self.text = text
        self.at = 0

    def _skip(self, pattern: re.Pattern[str]) -> str:
        found = pattern.match(self.text, self.at)
        if found is None:
            return ""
        self.at = found.end()
        return found.group()

    def _peek(self, ahead: int = 0) -> str:
        return self.text[self.at + ahead : self.at + ahead + 1]

    def read(self) -> Token:
        while self._skip(_IGNORED) or self._skip(_COMMENT):
            pass
        if token := self._symbol() or self._word():
            return token
        character = self._peek()
        if character == "-" or _is_digit(character):
            return self._number()
        if character == '"':
            return self._string()
        fault = (
            f"Invalid character {_shown(character)}."
            if character < " "
            else f"Unexpected character {_shown(character)}"
        )
        raise GraphQLSyntaxFault(fault)

    def _symbol(self) -> Token | None:
        """The end of the text, a punctuation mark or a spread."""
        character = self._peek()
        if not character:
            return END
        symbol = "..." if self.text.startswith("...", self.at) else character
        if symbol not in _PUNCTUATION:
            return None
        self.at += len(symbol)
        return Token(symbol)

    def _word(self) -> Token | None:
        name = self._skip(_NAME)
        return Token("Name", name) if name else None

    def _digits(self) -> None:
        if not _is_digit(self._peek()):
            raise GraphQLSyntaxFault(f"Invalid number, expected digit but got: {_shown(self._peek())}")
        while _is_digit(self._peek()):
            self.at += 1

    def _number(self) -> Token:
        start, kind = self.at, "Int"
        if self._peek() == "-":
            self.at += 1
        if self._peek() == "0":
            self.at += 1
            if _is_digit(self._peek()):
                raise GraphQLSyntaxFault(f"Invalid number, unexpected digit after 0: {_shown(self._peek())}")
        else:
            self._digits()
        if self._peek() == ".":
            self.at, kind = self.at + 1, "Float"
            self._digits()
        if self._peek() in ("e", "E"):
            self.at, kind = self.at + 1, "Float"
            if self._peek() in ("+", "-"):
                self.at += 1
            self._digits()
        return Token(kind, self.text[start : self.at])

    def _string(self) -> Token:
        if self.text.startswith('"""', self.at):
            return self._block_string()
        self.at += 1
        start = self.at
        while (character := self._peek()) != '"':
            if not character or character in "\n\r":
                raise GraphQLSyntaxFault("Unterminated string.")
            if character < " " and character != "\t":
                raise GraphQLSyntaxFault(f"Invalid character within String: \\u{ord(character):04X}.")
            self.at += 1
            if character == "\\":
                self._escape()
        self.at += 1
        return Token("String", self.text[start : self.at - 1])

    def _escape(self) -> None:
        kind = self._peek()
        self.at += 1
        if kind == "u":
            code = self.text[self.at : self.at + 4]
            if not re.fullmatch(r"[0-9A-Fa-f]{4}", code):
                raise GraphQLSyntaxFault(f"Invalid character escape sequence: \\u{code}.")
            self.at += 4
        elif kind not in _ESCAPES or not kind:
            shown = kind or "\0"
            raise GraphQLSyntaxFault(f"Invalid character escape sequence: \\{shown}.")

    def _block_string(self) -> Token:
        end = re.compile(r'(?<!\\)"""').search(self.text, self.at + 3)
        if end is None:
            raise GraphQLSyntaxFault("Unterminated block string.")
        value = self.text[self.at + 3 : end.start()]
        self.at = end.end()
        return Token("BlockString", value)


def _is_digit(character: str) -> bool:
    return character != "" and character in "0123456789"


class _Walk:
    """Walks a query, one token ahead, and raises at the first that cannot stand where it does."""

    def __init__(self, text: str) -> None:
        self.lexer = _Lexer(text)
        self.token = self.lexer.read()

    def _advance(self) -> Token:
        token, self.token = self.token, self.lexer.read()
        return token

    def _skip(self, kind: str) -> bool:
        if self.token.kind != kind:
            return False
        self._advance()
        return True

    def _expected(self, what: str, section: str = "") -> NoReturn:
        more = f"; for more information see {_SPEC}{section}" if section else ""
        raise GraphQLSyntaxFault(f"Expected {what}, found {self.token}{more}")

    def _expect(self, kind: str) -> None:
        if not self._skip(kind):
            self._expected(kind)

    def _name(self, section: str) -> str:
        if self.token.kind != "Name":
            self._expected("Name", section)
        return self._advance().value

    def _keyword(self, word: str) -> bool:
        return self.token == Token("Name", word)

    def _many(self, opener: str, closer: str, item: Callable[[], None]) -> None:
        self._expect(opener)
        item()
        while not self._skip(closer):
            item()

    def document(self) -> None:
        while self.token is not END:
            self._definition()

    def _definition(self) -> None:
        if self.token.kind == "{":
            self._selection_set()
        elif self.token.kind != "Name":
            self._described_definition()
        elif self.token.value in _TYPE_SYSTEM:
            self._type_system()
        elif self.token.value == "fragment":
            self._fragment()
        elif self.token.value in {"query", "mutation", "subscription"}:
            self._operation()
        else:
            self._expected(f'"{_DEFINITIONS}"')

    def _operation(self) -> None:
        self._advance()
        if self.token.kind == "Name":
            self._advance()
        if self.token.kind == "(":
            self._many("(", ")", self._variable_definition)
        self._directives()
        self._selection_set()

    def _variable_definition(self) -> None:
        self._variable()
        self._expect(":")
        self._type()
        if self._skip("="):
            self._value(constant=True)
        self._directives()

    def _variable(self) -> None:
        self._expect("$")
        self._name("Variable")

    def _type(self) -> None:
        if self._skip("["):
            self._type()
            self._expect("]")
        else:
            self._name("NamedType")
        self._skip("!")

    def _fragment(self) -> None:
        self._advance()
        if self._keyword("on"):
            raise GraphQLSyntaxFault(f"Unexpected {self.token}; fragment name can not be 'on'.")
        self._name("FragmentName")
        if not self._keyword("on"):
            self._expected('"on"')
        self._advance()
        self._name("NamedType")
        self._directives()
        self._selection_set()

    def _selection_set(self) -> None:
        self._many("{", "}", self._selection)

    def _selection(self) -> None:
        if self._skip("..."):
            self._spread()
            return
        self._name("Field")
        if self._skip(":"):
            self._name("Field")
        if self.token.kind == "(":
            self._arguments()
        self._directives()
        if self.token.kind == "{":
            self._selection_set()

    def _spread(self) -> None:
        if self._keyword("on"):
            self._advance()
            self._name("NamedType")
        elif self.token.kind == "Name":
            self._advance()
            self._directives()
            return
        self._directives()
        self._selection_set()

    def _arguments(self) -> None:
        self._many("(", ")", self._argument)

    def _argument(self) -> None:
        self._name("Argument")
        self._expect(":")
        self._value()

    def _directives(self) -> None:
        while self._skip("@"):
            self._name("Directive")
            if self.token.kind == "(":
                self._arguments()

    def _value(self, *, constant: bool = False) -> None:
        kind = self.token.kind
        if kind in {"Int", "Float", "String", "BlockString", "Name"}:
            self._advance()
        elif kind == "$" and not constant:
            self._variable()
        elif self._skip("["):
            while not self._skip("]"):
                self._value(constant=constant)
        elif self._skip("{"):
            while not self._skip("}"):
                self._name("ObjectField")
                self._expect(":")
                self._value(constant=constant)
        else:
            raise GraphQLSyntaxFault(f"Unexpected {self.token}")

    # Type definitions, which a query may hold and the gateway reads past.

    def _one_of(self, choices: str) -> str:
        if self.token.kind != "Name" or self.token.value not in choices.split("/"):
            self._expected(f'"{choices}"')
        return self._advance().value

    def _described_definition(self) -> None:
        described = self.token
        if described.kind in {"String", "BlockString"}:
            self._advance()
        if self.token.kind != "Name" or self.token.value not in _TYPE_SYSTEM - {"extend"}:
            raise GraphQLSyntaxFault(f"Unexpected {described}")
        self._type_system()

    def _type_system(self) -> None:
        kind = self._advance().value
        if kind == "directive":
            self._directive_definition()
        elif kind == "extend":
            kind = self._one_of(_EXTENDABLE)
            if not self._type_definition(kind):
                section = f"{_SECTIONS[kind]}Extension"
                raise GraphQLSyntaxFault(f"Unexpected {self.token}; for more information see {_SPEC}{section}")
        elif not self._type_definition(kind) and kind == "schema":
            self._expected("{")

    def _type_definition(self, kind: str) -> bool:
        """Whether anything follows the name, which an extension needs."""
        if kind != "schema":
            self._name(f"{_SECTIONS[kind]}Definition")
        before = self.token
        if kind in {"type", "interface"} and self._keyword("implements"):
            self._advance()
            self._separated("&", lambda: self._name("NamedType"))
        self._directives()
        self._type_content(kind)
        return self.token is not before

    def _type_content(self, kind: str) -> None:
        if kind == "union":
            if self._skip("="):
                self._separated("|", lambda: self._name("NamedType"))
            return
        items = {
            "schema": self._root_type,
            "type": self._field_definition,
            "interface": self._field_definition,
            "enum": self._enum_value,
            "input": self._input_value,
        }
        if kind in items and self.token.kind == "{":
            self._many("{", "}", items[kind])

    def _separated(self, separator: str, item: Callable[[], object]) -> None:
        self._skip(separator)
        item()
        while self._skip(separator):
            item()

    def _description(self) -> None:
        if self.token.kind in {"String", "BlockString"}:
            self._advance()

    def _root_type(self) -> None:
        self._one_of(_OPERATIONS)
        self._expect(":")
        self._name("NamedType")

    def _enum_value(self) -> None:
        self._description()
        self._name("EnumValue")
        self._directives()

    def _field_definition(self) -> None:
        self._description()
        self._name("FieldDefinition")
        if self.token.kind == "(":
            self._many("(", ")", self._input_value)
        self._expect(":")
        self._type()
        self._directives()

    def _input_value(self) -> None:
        self._description()
        self._name("InputValueDefinition")
        self._expect(":")
        self._type()
        if self._skip("="):
            self._value(constant=True)
        self._directives()

    def _directive_definition(self) -> None:
        self._expect("@")
        self._name("DirectiveDefinition")
        if self.token.kind == "(":
            self._many("(", ")", self._input_value)
        if self._keyword("repeatable"):
            self._advance()
        if not self._keyword("on"):
            self._expected('"on"')
        self._advance()
        self._separated("|", lambda: self._one_of(_LOCATIONS))


def syntax_fault(query: str) -> str | None:
    """Why the gateway cannot read the query, or None when it can."""
    try:
        _Walk(query).document()
    except GraphQLSyntaxFault as fault:
        return str(fault)
    return None
