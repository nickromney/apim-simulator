"""Reads JSON as Newtonsoft.Json does, which is how a live gateway reads a GraphQL request's body.

It accepts more than the standard allows (comments, single quotes, unquoted names, trailing commas),
and a fault names the path, line and position where reading stopped. Recorded on 2026-12-17;
tests/test_live_graphql.py replays every case.
"""

from __future__ import annotations

import re
from enum import Enum, auto
from typing import Any, NoReturn

from app.apim_expr_format import format_double

_SPECIAL_IN_PATH = re.compile(r"[. '/\"\[\]()\t\n\r\f\b\\\u0085  ]")
_NUMBER_CHARACTERS = frozenset("-+abcdefABCDEFxX.0123456789")
_SEPARATORS = frozenset("}],)/ \t\n\r")
_ESCAPES = {"b": "\b", "t": "\t", "n": "\n", "f": "\f", "r": "\r", "\\": "\\", '"': '"', "'": "'", "/": "/"}
_NET_NUMBER = re.compile(r"[-+]?(\d+\.?\d*|\.\d+)([eE][-+]?\d+)?")
_LONG = range(-(2**63), 2**63)


class JsonFault(Exception):
    """The text is not JSON that Newtonsoft.Json reads, or not the JSON that was wanted."""


class JsonCutShort(JsonFault):
    """The text ends inside a value, right after something complete."""


class Token(Enum):
    NONE = auto()
    COMMENT = auto()
    START_OBJECT = auto()
    START_ARRAY = auto()
    START_CONSTRUCTOR = auto()
    END_OBJECT = auto()
    END_ARRAY = auto()
    END_CONSTRUCTOR = auto()
    NAME = auto()
    VALUE = auto()
    UNDEFINED = auto()


class _State(Enum):
    START = auto()
    OPENED = auto()
    WITHIN = auto()
    AFTER_NAME = auto()
    AFTER_VALUE = auto()
    FINISHED = auto()


_OPENERS = {"{": (Token.START_OBJECT, "Object"), "[": (Token.START_ARRAY, "Array")}
_CLOSERS = {
    "}": (Token.END_OBJECT, "EndObject", "Object"),
    "]": (Token.END_ARRAY, "EndArray", "Array"),
    ")": (Token.END_CONSTRUCTOR, "EndConstructor", "Constructor"),
}
START_TOKENS = frozenset({Token.START_OBJECT, Token.START_ARRAY, Token.START_CONSTRUCTOR})
END_TOKENS = frozenset({Token.END_OBJECT, Token.END_ARRAY, Token.END_CONSTRUCTOR})


class _Scope:
    """An open object, array or constructor, and where in it the reader is."""

    def __init__(self, kind: str) -> None:
        self.kind = kind
        self.index = -1
        self.name = ""

    def path(self, so_far: str) -> str:
        if self.kind != "Object":
            return f"[{self.index}]"
        if _SPECIAL_IN_PATH.search(self.name):
            return "['" + self.name.replace("\\", "\\\\").replace("'", "\\'") + "']"
        return f".{self.name}" if so_far else self.name


class JsonReader:
    """Reads one token at a time. `token` and `value` hold the latest."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.at = 0
        self.line = 1
        self.line_start = 0
        self.state = _State.START
        self.scopes: list[_Scope] = []
        self.token = Token.NONE
        self.value: Any = None

    # Where the reader is.

    def path(self) -> str:
        scopes = self.scopes[:-1] if self.state is _State.OPENED else self.scopes
        written = ""
        for scope in scopes:
            written += scope.path(written)
        return written

    def fault(self, message: str) -> JsonFault:
        position = self.at - self.line_start
        unread = self.state is _State.START and position == 0 and self.token is not Token.COMMENT
        gap = "" if message.endswith("\n") else " " if message.endswith(".") else ". "
        return JsonFault(f"{message}{gap}Path '{self.path()}', line {0 if unread else self.line}, position {position}.")

    def _unexpected(self, character: str) -> JsonFault:
        return self.fault(f"Unexpected character encountered while parsing value: {character}.")

    def _peek(self, ahead: int = 0) -> str:
        return self.text[self.at + ahead : self.at + ahead + 1]

    def _has(self, ahead: int) -> bool:
        return self.at + ahead < len(self.text)

    def _step(self) -> None:
        """Past one character, counting lines."""
        character = self._peek()
        self.at += 1
        if character == "\r" and self._peek() == "\n":
            self.at += 1
        if character in "\r\n":
            self.line += 1
            self.line_start = self.at

    def _blanks(self) -> None:
        while self._peek().isspace() or self._peek() == "\0":
            self._step()

    # What was read.

    def _set(self, token: Token, value: Any = None) -> bool:
        self.token, self.value = token, value
        return True

    def _finished_value(self) -> None:
        if self.scopes:
            self.scopes[-1].index += 1

    def _set_value(self, value: Any, token: Token = Token.VALUE) -> bool:
        self._finished_value()
        self.state = _State.AFTER_VALUE if self.scopes else _State.FINISHED
        return self._set(token, value)

    def _open(self, token: Token, kind: str, value: Any = None) -> bool:
        self._finished_value()
        self.scopes.append(_Scope(kind))
        self.state = _State.OPENED
        return self._set(token, value)

    def _close(self) -> bool:
        token, name, kind = _CLOSERS[self._peek()]
        self.at += 1
        opened = self.scopes.pop().kind if self.scopes else "None"
        self.state = _State.AFTER_VALUE if self.scopes else _State.FINISHED
        if opened != kind:
            raise self.fault(f"JsonToken {name} is not valid for closing JsonType {opened}.")
        return self._set(token)

    # Reading.

    def read(self) -> bool:
        """The next token, or False at the end of the text."""
        while True:
            if self.state is _State.FINISHED:
                return self._after_everything()
            if self.state is _State.AFTER_VALUE:
                if self._after_value():
                    return True
            elif self.state is not _State.AFTER_NAME and self.scopes and self.scopes[-1].kind == "Object":
                return self._within_object()
            else:
                return self._value()

    def read_content(self) -> bool:
        """The next token that is not a comment."""
        while self.read():
            if self.token is not Token.COMMENT:
                return True
        return False

    def _after_everything(self) -> bool:
        self._blanks()
        if not self._peek():
            self._set(Token.NONE)
            return False
        if self._peek() == "/":
            return self._comment()
        raise self.fault(f"Additional text encountered after finished reading JSON content: {self._peek()}.")

    def _after_value(self) -> bool:
        self._blanks()
        character = self._peek()
        if not character:
            self.state = _State.FINISHED
            return False
        if character in _CLOSERS:
            return self._close()
        if character == "/":
            return self._comment()
        if character == ",":
            self.at += 1
            self.state = _State.WITHIN
            return False
        raise self.fault(f"After parsing a value an unexpected character was encountered: {character}.")

    def _within_object(self) -> bool:
        self._blanks()
        character = self._peek()
        if not character:
            return False
        if character == "}":
            return self._close()
        return self._comment() if character == "/" else self._name()

    def _name(self) -> bool:
        character = self._peek()
        if character in "\"'":
            name = self._quoted()
        elif _in_identifier(character):
            name = self._unquoted_name()
        else:
            raise self.fault(f"Invalid property identifier character: {character}.")
        self._blanks()
        if self._peek() != ":":
            got = self._peek() or "\0"
            raise self.fault(f"Invalid character after parsing property name. Expected ':' but got: {got}.")
        self.at += 1
        self.scopes[-1].name = name
        self.state = _State.AFTER_NAME
        return self._set(Token.NAME, name)

    def _unquoted_name(self) -> str:
        start = self.at
        while _in_identifier(self._peek()):
            self.at += 1
        character = self._peek()
        if not character:
            raise self.fault("Unexpected end while parsing unquoted property name.")
        if not character.isspace() and character != ":":
            raise self.fault(f"Invalid JavaScript property identifier character: {character}.")
        return self.text[start : self.at]

    def _value(self) -> bool:
        self._blanks()
        character = self._peek()
        if not character:
            return False
        if character in _OPENERS:
            self.at += 1
            return self._open(*_OPENERS[character])
        if character in "])":
            return self._close()
        if character == ",":
            return self._set_value(None, Token.UNDEFINED)
        return self._comment() if character == "/" else self._single_value(character)

    def _single_value(self, character: str) -> bool:
        """A value that holds no others, or a constructor."""
        if character in "\"'":
            return self._set_value(self._quoted())
        if character == "-" and self._peek(1) == "I":
            return self._word("-Infinity", float("-inf"), "-Infinity")
        if character in _NUMBER_STARTS:
            return self._set_value(self._number()[1])
        if character == "n":
            return self._null_or_new()
        if character == "u":
            self._word("undefined", None, "undefined")
            self.token = Token.UNDEFINED
            return True
        if character not in _WORDS:
            raise self._unexpected(character)
        return self._word(*_WORDS[character])

    def _null_or_new(self) -> bool:
        if not self._has(1):
            self.at += 1
            raise self.fault("Unexpected end when reading JSON.")
        if self._peek(1) == "u":
            return self._word("null", None, "null")
        if self._peek(1) == "e":
            return self._constructor()
        raise self._unexpected("n")

    def _matches(self, word: str) -> bool:
        """Past the word when the text holds it and then ends or separates. Stops where it differs."""
        if not self._has(len(word) - 1):
            self.at = len(self.text)
            raise self.fault("Unexpected end when reading JSON.")
        for character in word:
            if self._peek() != character:
                return False
            self.at += 1
        following = self._peek()
        return not following or following in _SEPARATORS or following == "\0"

    def _word(self, word: str, value: Any, name: str) -> bool:
        if not self._matches(word):
            raise self.fault(f"Error parsing {name} value.")
        return self._set_value(value)

    def _constructor(self) -> bool:
        if not self._matches("new"):
            raise self.fault("Unexpected content while parsing JSON.")
        self._blanks()
        start = self.at
        while self._peek().isalnum():
            self.at += 1
        name = self.text[start : self.at]
        self._blanks()
        if not self._peek():
            raise self.fault("Unexpected end while parsing constructor.")
        if self._peek() != "(":
            raise self.fault(f"Unexpected character while parsing constructor: {self._peek()}.")
        self.at += 1
        return self._open(Token.START_CONSTRUCTOR, "Constructor", name)

    def _comment(self) -> bool:
        self.at += 1
        if not self._has(1):
            raise self.fault("Unexpected end while parsing comment.")
        kind = self._peek()
        if kind not in "*/":
            raise self.fault(f"Error parsing comment. Expected: *, got {kind}.")
        self.at += 1
        while not (kind == "/" and self._peek() in ("", "\r", "\n")):
            if not self._peek():
                raise self.fault("Unexpected end while parsing comment.")
            if kind == "*" and self.text.startswith("*/", self.at):
                self.at += 2
                break
            self._step()
        return self._set(Token.COMMENT)

    def _number(self) -> tuple[str, int | float]:
        """A number's text and its value."""
        start = self.at
        while self._peek() and self._peek() in _NUMBER_CHARACTERS:
            self.at += 1
        following = self._peek()
        if following and not following.isspace() and following not in _SEPARATORS:
            raise self.fault(f"Unexpected character encountered while parsing number: {following}.")
        text = self.text[start : self.at]
        try:
            return text, _net_number(text)
        except ValueError:
            raise self.fault(f"Input string '{text}' is not a valid number.") from None

    def _quoted(self) -> str:
        quote = self._peek()
        self.at += 1
        read: list[str] = []
        while (character := self._peek()) != quote:
            if not character:
                raise self._unterminated(quote)
            if character == "\\":
                self.at += 1
                read.append(self._escape(quote))
            else:
                start = self.at
                self._step()
                read.append(self.text[start : self.at])
        self.at += 1
        # Escaped surrogates pair up here; one left alone becomes the replacement character.
        return "".join(read).encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")

    def _unterminated(self, quote: str) -> JsonFault:
        return self.fault(f"Unterminated string. Expected delimiter: {quote}.")

    def _escape(self, quote: str) -> str:
        character = self._peek()
        if not character:
            raise self._unterminated(quote)
        self.at += 1
        if character != "u":
            if character not in _ESCAPES:
                raise self.fault(f"Bad JSON escape sequence: \\{character}.")
            return _ESCAPES[character]
        if not self._has(4):
            raise self.fault("Unexpected end while parsing Unicode escape sequence.")
        code = self.text[self.at : self.at + 4]
        if not re.fullmatch(r"[0-9A-Fa-f]{4}", code):
            raise self.fault(f"Invalid Unicode escape sequence: \\u{code}.")
        self.at += 4
        return chr(int(code, 16))

    # Reading what a string is wanted from.

    def read_text(self) -> str | None:
        """The next value as a string: numbers and booleans keep their text, and nothing else converts."""
        while True:
            self._blanks()
            character = self._peek()
            if character != "/":
                break
            self._comment()
        if not character:
            self._set(Token.NONE)
            return None
        return self._text_of(character)

    def _text_of(self, character: str) -> str | None:
        if character in "\"'":
            self._set_value(self._quoted())
        elif character in _NUMBER_STARTS and self._peek(1) != "I":
            self._set_value(self._number()[0])
        elif character in "tfNI-":
            word, _, name = _WORDS.get(character, ("-Infinity", None, "-Infinity"))
            self._word(word, word, name)
        elif character == "n":
            self._null_text()
        elif character == ",":
            self._unexpected_comma()
        else:
            self.at += 1
            raise self._unexpected(character)
        return self.value

    def _unexpected_comma(self) -> NoReturn:
        self.at += 1
        raise self._unexpected(",")

    def _null_text(self) -> None:
        if self._peek(1) != "u":
            self.at += 2
            raise self._unexpected(self.text[self.at - 1])
        self._word("null", None, "null")

    def skip(self) -> None:
        """Past what the object or array just opened, or the name just read, holds."""
        if self.token is Token.NAME:
            self.read()
        if self.token in START_TOKENS:
            self.skip_rest()

    def skip_rest(self) -> None:
        """Past the end of the object or array that is open."""
        depth = len(self.scopes)
        while self.read() and len(self.scopes) >= depth:
            pass


_NUMBER_STARTS = frozenset("-.0123456789")
_WORDS: dict[str, tuple[str, Any, str]] = {
    "t": ("true", True, "boolean"),
    "f": ("false", False, "boolean"),
    "N": ("NaN", float("nan"), "NaN"),
    "I": ("Infinity", float("inf"), "Infinity"),
}


def _in_identifier(character: str) -> bool:
    return character != "" and (character.isalnum() or character in "_$")


def _net_number(text: str) -> int | float:
    """A number's value: a leading 0 means octal, and 0x hexadecimal."""
    if len(text) > 1 and text[0] == "0" and text[1] not in ".eE":
        hexadecimal = text[1] in "xX"
        return int(text[2:] if hexadecimal else text, 16 if hexadecimal else 8)
    if re.fullmatch(r"-?\d+", text):
        return int(text)
    if not _NET_NUMBER.fullmatch(text):
        raise ValueError(text)
    return float(text)


def read_value(reader: JsonReader) -> Any:
    """The value the reader is on, with everything it holds."""
    if reader.token not in START_TOKENS:
        return None if reader.token is Token.UNDEFINED else reader.value
    if reader.token is Token.START_OBJECT:
        return _read_object(reader)
    items = []
    while _read_on(reader):
        items.append(read_value(reader))
    return items


def _read_object(reader: JsonReader) -> Any:
    named: dict[str, Any] = {}
    while _read_on(reader):
        name = reader.value
        if not reader.read_content():
            raise _cut_short(reader)
        value = read_value(reader)
        # Json.NET's own names: `$ref` points at an object read before, and `$type` names a .NET type.
        if name == "$ref" and not named:
            reader.skip_rest()
            return None
        if name != "$type" or named:
            named[name] = value
    return named


def _read_on(reader: JsonReader) -> bool:
    """Whether there is another item or name, rather than the end of this object or array."""
    if not reader.read_content():
        raise _cut_short(reader)
    return reader.token not in END_TOKENS


def _cut_short(reader: JsonReader) -> JsonFault:
    """Text that ends inside a value: after something complete the reader closes first, and says more."""
    if reader.token is Token.NONE:
        return JsonCutShort(str(reader.fault("Unexpected end when deserializing object.")))
    return JsonFault("Unexpected end when reading token. Path ''.")


def parse_container(text: str, opening: Token) -> Any:
    """One whole object or array, as JObject.Parse and JArray.Parse read it. Nothing may follow it."""
    reader = JsonReader(text.removeprefix("\ufeff"))
    if not reader.read_content() or reader.token is not opening:
        raise JsonFault("The text does not hold the expected kind of value.")
    value = read_value(reader)
    if reader.read_content():
        raise reader.fault("Additional text encountered after finished reading JSON content")
    return value


def json_number(value: float) -> str:
    """A double as Newtonsoft.Json writes it: always with a point or an exponent."""
    text = format_double(value, 17)
    return text if set(text) & set(".EN\u221e") else f"{text}.0"


_WRITTEN_ESCAPES = re.compile(r'[\x00-\x1f"\\\x85\u2028\u2029]')
_SHORT_ESCAPES = {value: name for name, value in _ESCAPES.items() if name not in "'/"}


def _written(match: re.Match[str]) -> str:
    character = match[0]
    return f"\\{_SHORT_ESCAPES[character]}" if character in _SHORT_ESCAPES else f"\\u{ord(character):04x}"


def write_compact(value: Any) -> str:
    """JsonConvert.SerializeObject: no spaces, and only what must be escaped is."""
    if isinstance(value, dict):
        return "{" + ",".join(f"{write_compact(str(name))}:{write_compact(item)}" for name, item in value.items()) + "}"
    if isinstance(value, list):
        return "[" + ",".join(map(write_compact, value)) + "]"
    if isinstance(value, str):
        return '"' + _WRITTEN_ESCAPES.sub(_written, value) + '"'
    if isinstance(value, float):
        return json_number(value)
    if isinstance(value, bool):
        return "true" if value else "false"
    return "null" if value is None else str(value)
