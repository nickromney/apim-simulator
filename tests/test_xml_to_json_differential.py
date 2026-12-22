"""xml-to-json reads a document the same way through expat events as through the DOM it replaced.

`xml_to_json_document` first reads expat's events directly and gives up (to the minidom reader below)
for anything it has not been shown to treat identically: a DOCTYPE, deep nesting, and any error.
(Namespaces are covered by test_xml_to_json_namespaces.py.) The reference here is the earlier DOM-only implementation; the generator mixes the node kinds
whose boundaries decide the result (text split by comments, CDATA beside text, repeated names) with
malformed documents, and compares the JSON text, so key order counts.
"""

from __future__ import annotations

import json
import random
from typing import Any
from xml.dom.minidom import Element as DomElement
from xml.dom.minidom import Node

import pytest
from defusedxml import minidom

import app.policy_xml_json as subject
from app.policy_xml_json import _DIRECT, _JAVASCRIPT_FRIENDLY, _json_name, xml_to_json_document


def _reference_children(element: DomElement, names: Any, always_array: bool) -> dict[str, list[Any]]:
    children: dict[str, list[Any]] = {}
    for child in element.childNodes:
        if child.nodeType == Node.ELEMENT_NODE:
            name = _json_name(child.tagName)
            children.setdefault(name, []).append(_reference_element(child, names, always_array))
        elif child.nodeType == Node.CDATA_SECTION_NODE:
            children[names.cdata] = ["".join([*children.get(names.cdata, []), child.data])]
        elif child.nodeType == Node.TEXT_NODE and child.data.strip():
            children[names.text] = ["".join([*children.get(names.text, []), child.data]).strip()]
    return children


def _reference_element(element: DomElement, names: Any, always_array: bool) -> Any:
    result: dict[str, Any] = {names.attribute + _json_name(name): value for name, value in element.attributes.items()}
    children = _reference_children(element, names, always_array)
    if not result and not children:
        return None
    if not result and set(children) == {names.text}:
        text = children[names.text][0]
        return {names.text: text} if names.wraps_text else text
    for name, values in children.items():
        result[name] = values if always_array or len(values) > 1 else values[0]
    return result


def _reference(xml: bytes, kind: str, always_array: bool) -> dict[str, Any]:
    names = _JAVASCRIPT_FRIENDLY if kind == "javascript-friendly" else _DIRECT
    root = minidom.parseString(xml).documentElement
    value = _reference_element(root, names, always_array)
    return {_json_name(root.tagName): [value] if always_array else value}


_TAGS = ["a", "b", "item", "cdata_section", "x1", "_u", "é", "n-m", "n.m"]
_PREFIXED = ["s:a", "ns:b", "xml:lang"]
_TEXTS = [
    "",
    " ",
    "hello",
    "  padded  ",
    "a b",
    "x &amp; y",
    "&#65;&#x42;",
    "\n\t",
    "é ü",
    "<tag>".replace("<", "&lt;"),
    "1",
]


def _attributes(rng: random.Random, prefixed: bool) -> str:
    out: list[str] = []
    for _ in range(rng.randrange(3)):
        name = rng.choice(["id", "k", "v", "Zed", "a1"])
        if name not in "".join(out):
            out.append(f' {name}="{rng.choice(["", "1", "a b", "x&amp;y", "é"])}"')
    if prefixed and rng.random() < 0.5:
        out.append(rng.choice([' xmlns:s="urn:s"', ' xmlns="urn:d"', ' s:attr="1"', ' xml:lang="en"']))
    return "".join(out)


def _content(rng: random.Random, depth: int, prefixed: bool) -> str:
    parts: list[str] = []
    for _ in range(rng.randrange(0, 6)):
        kind = rng.randrange(9)
        if kind <= 2:
            parts.append(rng.choice(_TEXTS))
        elif kind == 3:
            parts.append(f"<![CDATA[{rng.choice(['', 'c', ' c ', 'a&b<c', 'x]]'])}]]>")
        elif kind == 4:
            parts.append(rng.choice(["<!-- c -->", "<!---->", "<?pi data?>", "<?pi?>"]))
        elif depth < 4:
            parts.append(_element(rng, depth + 1, prefixed))
        else:
            parts.append(rng.choice(_TEXTS))
    return "".join(parts)


def _element(rng: random.Random, depth: int, prefixed: bool) -> str:
    tag = rng.choice(_PREFIXED) if prefixed and rng.random() < 0.15 else rng.choice(_TAGS)
    if rng.random() < 0.15:
        return f"<{tag}{_attributes(rng, prefixed)} />"
    return f"<{tag}{_attributes(rng, prefixed)}>{_content(rng, depth, prefixed)}</{tag}>"


def _document(rng: random.Random) -> bytes:
    body = _element(rng, 0, prefixed=rng.random() < 0.3)
    prolog = rng.choice(["", '<?xml version="1.0" encoding="utf-8"?>', '<?xml version="1.0"?>\n', "<!-- lead -->"])
    if rng.random() < 0.08:
        prolog += rng.choice(
            ["<!DOCTYPE a>", '<!DOCTYPE a [<!ENTITY e "v">]>', '<!DOCTYPE a SYSTEM "http://x.test/a.dtd">']
        )
    text = prolog + body + rng.choice(["", "\n", "<!-- trail -->"])
    if rng.random() < 0.2:  # damage it
        index = rng.randrange(len(text) + 1)
        text = rng.choice([text[:index], text[:index] + text[index + 1 :], text[:index] + "<" + text[index:]])
    if rng.random() < 0.05:
        text = text.replace("é", "\xe9")
    return text.encode("utf-8", errors="replace")


def _outcome(call: Any, *args: Any, **kwargs: Any) -> str:
    try:
        return json.dumps(call(*args, **kwargs), ensure_ascii=False)
    except Exception as exc:  # noqa: BLE001 - the error class and text are part of what is compared
        return f"{type(exc).__name__}: {exc}"


@pytest.mark.parametrize("kind", ["direct", "javascript-friendly"])
@pytest.mark.parametrize("always_array", [False, True])
def test_xml_to_json_matches_the_dom_reader_on_random_documents(kind: str, always_array: bool) -> None:
    rng = random.Random(f"{kind}{always_array}")
    outcomes = {"converted": 0, "failed": 0}
    for _ in range(1500):
        xml = _document(rng)
        expected = _outcome(_reference, xml, kind, always_array)
        actual = _outcome(xml_to_json_document, xml, kind=kind, always_array_child_elements=always_array)
        assert actual == expected, xml
        outcomes[
            "failed" if expected.startswith(("ExpatError", "Entit", "DTD", "TypeError", "Recursion")) else "converted"
        ] += 1
    assert outcomes["converted"] > 400 and outcomes["failed"] > 40


def test_the_fast_reader_handles_plain_documents_and_hands_the_rest_to_the_dom() -> None:
    plain = b'<a k="1"><b>t</b><!-- c --><b> u </b><![CDATA[x]]></a>'
    assert subject._FastReader(_DIRECT, False).read(plain) == _reference(plain, "direct", False)
    for needs_dom in (
        b'<s:a xmlns:s="urn:s"/>',
        b'<a xmlns="urn:d"/>',
        b"<!DOCTYPE a><a/>",
        b"<a>" * 60 + b"</a>" * 60,
    ):
        with pytest.raises(subject._NeedsMinidom):
            subject._FastReader(_DIRECT, False).read(needs_dom)
        assert xml_to_json_document(needs_dom) == _reference(needs_dom, "direct", False)


def test_text_split_by_a_comment_keeps_the_double_strip_of_the_dom_reader() -> None:
    xml = b"<a>one <!-- c --> two</a>"
    assert xml_to_json_document(xml) == {"a": "one two"} == _reference(xml, "direct", False)
    xml = b"<a>one  two</a>"
    assert xml_to_json_document(xml) == {"a": "one  two"}


def test_a_deeply_nested_document_is_left_to_the_recursive_reader() -> None:
    xml = b"<a>" * 5000 + b"x" + b"</a>" * 5000
    assert _outcome(xml_to_json_document, xml) == _outcome(_reference, xml, "direct", False)


@pytest.mark.parametrize("kind", ["direct", "javascript-friendly"])
@pytest.mark.parametrize(
    "xml",
    [
        b"<a><b> x </b><c>  </c><d/><e>t<!-- c --> u</e></a>",
        b'<a><b k="1"> x </b><c><![CDATA[ y ]]></c><d> z <![CDATA[w]]></d></a>',
        b"<a><b>one</b><b> two </b><b></b><b> </b></a>",
        b"<a> text <b/> more </a>",
        b"<a>\n  <b>1</b>\n  <b>2</b>\n</a>",
        b"<a>  </a>",
        b"<a> padded </a>",
    ],
)
def test_elements_holding_only_text_read_as_the_dom_reader_reads_them(xml: bytes, kind: str) -> None:
    for always_array in (False, True):
        assert _outcome(xml_to_json_document, xml, kind=kind, always_array_child_elements=always_array) == _outcome(
            _reference, xml, kind, always_array
        )
