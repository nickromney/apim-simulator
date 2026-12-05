"""Lay a policy document out as a live APIM returns it.

Azure does not hand back the text it was sent. Reading a policy as ``rawxml``
returns it re-written: one element per line, a tab per level, CRLF between
lines, attributes in double quotes, the XML declaration and blank lines gone.
Text is left on its element's line exactly as written, and so is every
expression, whose quotes, ``&&`` and ``<`` come back unescaped.

These rules reproduce what a Developer-tier service returned for the documents
in ``tests/fixtures/azure_policy_format.json`` (2026-12-05). They match .NET's
``XmlTextWriter`` with tab indentation: an element holding text or CDATA is
"mixed", and nothing inside a mixed element is indented.

This module imports only the raw-XML scanner from the gateway.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass, field

from app.policy_rawxml import _expression_end

_EXPRESSION_STARTS = ("@(", "@{")
_NAME = re.compile(r"[^\s/>=]+")
NEWLINE = "\r\n"


@dataclass
class _Open:
    name: str
    mixed: bool = False


@dataclass
class _Writer:
    out: list[str] = field(default_factory=list)
    stack: list[_Open] = field(default_factory=list)

    def _indent(self, *, closing: bool = False) -> None:
        if not self.out:
            return
        if not self.stack:
            self.out.append(NEWLINE)
        elif not self.stack[-1].mixed:
            self.out.append(NEWLINE + "\t" * (len(self.stack) - (1 if closing else 0)))

    def start(self, name: str, attributes: list[tuple[str, str]], *, empty: bool) -> None:
        self._indent()
        rendered = "".join(f' {key}="{value}"' for key, value in attributes)
        self.out.append(f"<{name}{rendered}" + (" />" if empty else ">"))
        if not empty:
            self.stack.append(_Open(name))

    def end(self) -> None:
        self._indent(closing=True)
        self.out.append(f"</{self.stack.pop().name}>")

    def comment(self, text: str) -> None:
        self._indent()
        self.out.append(text)

    def content(self, text: str) -> None:
        if self.stack:
            self.stack[-1].mixed = True
        self.out.append(text)


def _is_expression(text: str) -> bool:
    return text.lstrip().startswith(_EXPRESSION_STARTS)


def _attribute(raw: str) -> str:
    """An attribute value as the writer escapes it; an expression is returned as written."""
    if _is_expression(raw):
        return raw
    # An XML parser turns literal white space in an attribute into spaces before any reference is read.
    value = html.unescape(re.sub(r"\r\n|[\r\n\t]", " ", raw))
    value = value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")
    return value.replace("\n", "&#xA;").replace("\r", "&#xD;")


def _text(raw: str) -> str:
    """Element text as the writer escapes it; an expression is returned as written."""
    if _is_expression(raw):
        return raw
    value = html.unescape(raw.replace("\r\n", "\n"))
    return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _attribute_at(xml: str, index: int) -> tuple[str, str, int]:
    """Read the attribute at xml[index]: its name, its value as written back, and where it ends."""
    key = _NAME.match(xml, index)
    if key is None:
        raise ValueError("not an attribute")
    index = key.end()
    while xml[index].isspace() or xml[index] == "=":
        index += 1
    quote = xml[index]
    if quote not in "\"'":
        raise ValueError("unquoted attribute")
    start = index + 1
    # An expression may hold the quote that delimits it; find where it closes first.
    scan = _expression_end(xml, start + 1) if xml.startswith(_EXPRESSION_STARTS, start) else start
    end = xml.index(quote, scan)
    return key.group(), _attribute(xml[start:end]), end + 1


def _tag(xml: str, index: int) -> tuple[str, list[tuple[str, str]], bool, int]:
    """Read the start tag at xml[index]: its name, attributes, whether it closes itself, and where it ends."""
    name = _NAME.match(xml, index + 1)
    if name is None:
        raise ValueError("not a tag")
    attributes: list[tuple[str, str]] = []
    index = name.end()
    while True:
        while xml[index].isspace():
            index += 1
        if xml.startswith("/>", index):
            return name.group(), attributes, True, index + 2
        if xml[index] == ">":
            return name.group(), attributes, False, index + 1
        key, value, index = _attribute_at(xml, index)
        attributes.append((key, value))


def _text_end(xml: str, index: int) -> int:
    """Where the text starting at xml[index] stops: at the next tag outside an expression."""
    if _is_expression(xml[index:]):
        opening = index + len(xml[index:]) - len(xml[index:].lstrip()) + 1
        index = _expression_end(xml, opening)
    end = xml.find("<", index)
    return len(xml) if end < 0 else end


def _markup(writer: _Writer, xml: str, index: int) -> int | None:
    """Write the declaration, comment, CDATA section or end tag at xml[index]; None if it is none of those."""
    if xml.startswith("<?", index):
        return xml.index("?>", index) + 2
    if xml.startswith("<!--", index):
        end = xml.index("-->", index) + 3
        writer.comment(xml[index:end])
        return end
    if xml.startswith("<![CDATA[", index):
        end = xml.index("]]>", index) + 3
        writer.content(xml[index:end])
        return end
    if xml.startswith("</", index):
        writer.end()
        return xml.index(">", index) + 1
    return None


def _element_or_text(writer: _Writer, xml: str, index: int) -> int:
    if xml[index] == "<":
        name, attributes, empty, end = _tag(xml, index)
        writer.start(name, attributes, empty=empty)
        return end
    end = _text_end(xml, index)
    if xml[index:end].strip():
        writer.content(_text(xml[index:end]))
    return end


def format_policy_rawxml(xml: str) -> str:
    """The document as Azure returns it for ``format=rawxml``. Raises ValueError when it cannot be read."""
    writer = _Writer()
    index = 0
    try:
        while index < len(xml):
            after_markup = _markup(writer, xml, index)
            index = after_markup if after_markup is not None else _element_or_text(writer, xml, index)
    except IndexError as exc:
        raise ValueError("The policy document is not well formed") from exc
    if writer.stack:
        raise ValueError("The policy document is not well formed")
    return "".join(writer.out)


def as_azure_returns(xml: str) -> str:
    """A saved policy or fragment as Azure lays it out on read; one that cannot be read is returned as saved."""
    try:
        return format_policy_rawxml(xml)
    except ValueError:
        return xml
