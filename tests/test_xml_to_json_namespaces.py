"""xml-to-json reads a namespaced document through expat's events as the DOM reader does.

The DOM reader (the namespace-aware expat builder behind `defusedxml.minidom.parseString`) names a prefixed
element `prefix:local`, adds each declaration as an `xmlns` / `xmlns:prefix` attribute ahead of the
element's own attributes, and the policy then spells every colon `$`. The fast reader has to give the same
JSON text, key order included, and the same error for a document the DOM reader refuses (an unbound prefix,
a duplicate attribute after resolution, a redefined `xml` prefix).
"""

from __future__ import annotations

import random

import pytest

import app.policy_xml_json as subject
from app.policy_xml_json import _DIRECT, xml_to_json_document
from tests.test_xml_to_json_differential import _outcome, _reference

_PREFIXES = ["a", "b", "soap", "xsi", "m", "xml", "xmlns", "é", "p1"]
_URIS = ["urn:a", "urn:b", "http://e.test/x?y=1&amp;z=2", "", "urn:a", "http://www.w3.org/XML/1998/namespace", "urn:é"]
_LOCALS = ["Item", "Body", "x", "a-b", "a.b", "é", "_u", "cdata_section", "t", "Envelope"]
_TEXTS = ["", " ", "\n", "x", " y ", "a&amp;b", "t:ime 12:30"]


def _qname(rng: random.Random, scope: list[str]) -> str:
    roll = rng.random()
    if roll < 0.45 and scope:
        return f"{rng.choice(scope)}:{rng.choice(_LOCALS)}"
    if roll < 0.5:
        return f"{rng.choice(_PREFIXES)}:{rng.choice(_LOCALS)}"  # possibly unbound
    return rng.choice(_LOCALS)


def _declarations(rng: random.Random, scope: list[str]) -> tuple[str, list[str]]:
    out, inner = "", list(scope)
    for _ in range(rng.choice([0, 0, 1, 1, 2, 3])):
        if rng.random() < 0.25:
            out += f' xmlns="{rng.choice(_URIS)}"'
        else:
            prefix = rng.choice(_PREFIXES)
            out += f" xmlns:{prefix}='{rng.choice(_URIS)}'"
            inner.append(prefix)
    return out, inner


def _element(rng: random.Random, depth: int, scope: list[str]) -> str:
    declared, inner = _declarations(rng, scope)
    name = _qname(rng, inner)
    attributes = ""
    for _ in range(rng.choice([0, 0, 1, 2, 3])):
        attribute = rng.choice([rng.choice(_LOCALS), _qname(rng, inner), "xml:lang", "id", "xmlnsfoo"])
        attributes += f' {attribute}="{rng.choice(["v", "", "a b", "&amp;"])}"'
    attributes = declared + attributes if rng.random() < 0.6 else attributes + declared
    if depth > 3 or rng.random() < 0.15:
        return rng.choice([f"<{name}{attributes}/>", f"<{name}{attributes}></{name}>"])
    parts = []
    for _ in range(rng.randint(0, 5)):
        roll = rng.random()
        if roll < 0.3:
            parts.append(rng.choice(_TEXTS))
        elif roll < 0.4:
            parts.append(f"<![CDATA[{rng.choice(['', 'c', ' c '])}]]>")
        elif roll < 0.5:
            parts.append(rng.choice(["<!-- c -->", "<?pi d?>"]))
        else:
            parts.append(_element(rng, depth + 1, inner))
    return f"<{name}{attributes}>{''.join(parts)}</{name}>"


@pytest.mark.parametrize("kind", ["direct", "javascript-friendly"])
@pytest.mark.parametrize("always_array", [False, True])
def test_namespaced_documents_read_as_the_dom_reader_reads_them(kind: str, always_array: bool) -> None:
    rng = random.Random(f"ns{kind}{always_array}")
    converted = 0
    for _ in range(1500):
        xml = ('<?xml version="1.0"?>' * rng.randint(0, 1) + _element(rng, 0, [])).encode()
        if rng.random() < 0.03:
            xml = xml[: rng.randrange(1, len(xml))]
        expected = _outcome(_reference, xml, kind, always_array)
        assert _outcome(xml_to_json_document, xml, kind=kind, always_array_child_elements=always_array) == expected, xml
        converted += not expected.startswith(("ExpatError", "Entit", "DTD"))
    assert converted > 150


def test_a_soap_envelope_is_read_without_the_dom() -> None:
    xml = (
        b'<s:Envelope xmlns:s="urn:s" xmlns="urn:d" xml:lang="en"><s:Body><Op s:id="1" k="v">t</Op>'
        b'<m:Op xmlns:m="urn:m" xmlns:s="urn:s2"/></s:Body></s:Envelope>'
    )
    fast = subject._NamespacedFastReader(_DIRECT, False).read(xml)
    assert fast == _reference(xml, "direct", False)
    assert list(fast["s$Envelope"]) == ["@xmlns$s", "@xmlns", "@xml$lang", "s$Body"]
    assert fast["s$Envelope"]["s$Body"]["Op"] == {"@s$id": "1", "@k": "v", "#text": "t"}


def test_an_undeclared_default_namespace_is_a_null_attribute() -> None:
    xml = b'<a xmlns="urn:d"><b xmlns=""/></a>'
    assert xml_to_json_document(xml) == _reference(xml, "direct", False)
    assert xml_to_json_document(xml)["a"]["b"] == {"@xmlns": None}


@pytest.mark.parametrize(
    "xml",
    [
        b"<s:a/>",
        b'<a xmlns:s="urn:s" xmlns:t="urn:s" s:x="1" t:x="2"/>',
        b'<a xmlns:xml="urn:other"/>',
        b'<!DOCTYPE a [<!ENTITY e "x">]><a xmlns:s="urn:s">&e;</a>',
    ],
)
def test_documents_the_dom_reader_refuses_are_refused_with_its_error(xml: bytes) -> None:
    assert _outcome(xml_to_json_document, xml) == _outcome(_reference, xml, "direct", False)
    assert not _outcome(xml_to_json_document, xml).startswith("{")


def test_a_document_without_xmlns_keeps_the_plain_reader_and_its_fallback_for_prefixes() -> None:
    xml = b'<a xml:lang="en"><b>t</b></a>'
    with pytest.raises(subject._NeedsMinidom):
        subject._FastReader(_DIRECT, False).read(xml)
    assert xml_to_json_document(xml) == _reference(xml, "direct", False) == {"a": {"@xml$lang": "en", "b": "t"}}
