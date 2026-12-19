"""json-to-xml against the straightforward per-character implementation it replaced.

The reference below is the earlier code, kept as an oracle: every property name is checked one
character at a time, every string is tried against both date patterns, and every value (scalar or
not) is sorted into attributes, namespaces and children. The fast paths in app/policy_xml_json.py
must give the same text for any JSON document and any option set.
"""

from __future__ import annotations

import random
import re
from typing import Any
from xml.sax.saxutils import escape, quoteattr

import pytest
from fastapi import HTTPException

import app.policy_xml_json as subject
from app.policy_xml_json import _EPOCH_DATE, _ISO_DATE, _NIL, _dotnet_date, _JsonToXmlOptions, json_to_xml_document

_NAME_START = re.compile(r"[A-Za-z_:]")
_NAME_CHAR = re.compile(r"[A-Za-z0-9_.:\-]")


def _ref_xml_name(name: str, options: _JsonToXmlOptions) -> str:
    if not name:
        return "_"
    kept = "".join(
        char if (_NAME_START if index == 0 else _NAME_CHAR).fullmatch(char) else "_" for index, char in enumerate(name)
    )
    return kept if options.separator == ":" else kept.replace(":", "_")


def _ref_scalar_text(value: Any, options: _JsonToXmlOptions) -> str:
    if isinstance(value, bool):
        return "True" if value else "False"
    if isinstance(value, str) and options.parse_date and (_ISO_DATE.fullmatch(value) or _EPOCH_DATE.fullmatch(value)):
        return _dotnet_date(value)
    return "" if value is None else str(value)


def _ref_namespace_declaration(key: str, options: _JsonToXmlOptions) -> str | None:
    marker = options.namespace_prefix
    if not marker or not key.startswith(marker):
        return None
    rest = key[len(marker) :]
    if not rest:
        return ""
    if options.separator == ":" and rest.startswith(":"):
        return _ref_xml_name(rest[1:], options)
    return _ref_xml_name(rest, options) if not rest[0].isalnum() else None


def _ref_split(value: dict[str, Any], options: _JsonToXmlOptions) -> subject._XmlParts:
    parts = subject._XmlParts([], {}, [])
    for key, item in value.items():
        prefix = _ref_namespace_declaration(key, options)
        if prefix is not None:
            parts.namespaces[prefix] = _ref_scalar_text(item, options)
        elif options.attribute_block and key == options.attribute_block and isinstance(item, dict):
            for name, attribute in item.items():
                if attribute is None or isinstance(attribute, (dict, list)):
                    raise HTTPException(status_code=500, detail=f"json-to-xml attribute {name} must be a single value")
                parts.attributes.append((_ref_xml_name(name, options), _ref_scalar_text(attribute, options)))
        else:
            parts.children.append((key, item))
    return parts


def _ref_json_to_xml(name: str, value: Any, options: _JsonToXmlOptions, default_namespace: str = "") -> str:
    if isinstance(value, list) and value:
        return "".join(_ref_json_to_xml(name, item, options, default_namespace) for item in value)
    tag = _ref_xml_name(name, options)
    parts = _ref_split(value, options) if isinstance(value, dict) else subject._XmlParts([], {}, [])
    if ":" not in tag and default_namespace and "" not in parts.namespaces:
        parts.namespaces[""] = ""
    default_namespace = parts.namespaces.get("", default_namespace)
    written = [*parts.attributes, *subject._namespace_attributes(tag, parts.namespaces)]
    attrs = "".join(f" {attr}={quoteattr(attr_value)}" for attr, attr_value in written)
    if value is None:
        return f"<{tag} {_NIL}{attrs} />"
    if isinstance(value, (dict, list)):
        inner = "".join(_ref_json_to_xml(key, item, options, default_namespace) for key, item in parts.children)
    else:
        inner = escape(_ref_scalar_text(value, options))
    return f"<{tag}{attrs}>{inner}</{tag}>" if inner else f"<{tag}{attrs} />"


def _ref_document(
    payload: Any, *, separator: str, namespace_prefix: str, attribute_block: str, parse_date: bool
) -> str:
    options = _JsonToXmlOptions(separator, namespace_prefix, attribute_block, parse_date)
    if (namespace_prefix or attribute_block) and isinstance(payload, dict):
        children = _ref_split(payload, options).children
        return "".join(_ref_json_to_xml(name, value, options) for name, value in children)
    if isinstance(payload, list):
        payload = {"Array": payload}
    return _ref_json_to_xml("Document", payload, options)


_NAMES = [
    "a", "Name", "_x", "9lives", "a-b", "a.b", "a b", "a:b", ":x", "x:", "é", "naïve", "名前", "", "-lead", ".lead",
    "xmlns", "xmlns:a", "xmlns_a", "xmlns:", "#attrs", "p:q:r", "a\nb", "a\u00b2", "\u0663x", "sku", "qty",
]  # fmt: skip
_STRINGS = [
    "", "plain", "2026-12-18T10:11:12Z", "2026-12-18T10:11:12.5+01:00", "2026-12-18T10:11:12", "/Date(1700000000000)/",
    "/Date(x)/", "/path", "0", "12", "٢٠٢٦-١٢-١٨T١٠:١١:١٢Z", "2026-13-45T99:99:99Z", "a<b&c>d", 'q"uote', "\u00b2",
]  # fmt: skip


def _random_value(rng: random.Random, depth: int) -> Any:
    kind = rng.randrange(9 if depth < 4 else 5)
    if kind == 0:
        return rng.choice(_STRINGS)
    if kind == 1:
        return rng.choice([0, 1, -7, 3.5, 1e20])
    if kind == 2:
        return rng.choice([True, False])
    if kind == 3:
        return None
    if kind == 4:
        return []
    if kind in (5, 6):
        return {rng.choice(_NAMES): _random_value(rng, depth + 1) for _ in range(rng.randrange(0, 5))}
    return [_random_value(rng, depth + 1) for _ in range(rng.randrange(0, 4))]


@pytest.mark.parametrize("separator", ["_", ":"])
@pytest.mark.parametrize("namespace_prefix", ["", "xmlns", "ns"])
@pytest.mark.parametrize("attribute_block", ["", "#attrs"])
@pytest.mark.parametrize("parse_date", [True, False])
def test_json_to_xml_matches_the_reference_for_random_documents(
    separator: str, namespace_prefix: str, attribute_block: str, parse_date: bool
) -> None:
    rng = random.Random(f"{separator}{namespace_prefix}{attribute_block}{parse_date}")
    options = {
        "separator": separator,
        "namespace_prefix": namespace_prefix,
        "attribute_block": attribute_block,
        "parse_date": parse_date,
    }
    compared = 0
    for _ in range(150):
        payload = _random_value(rng, 0)
        try:
            expected = _ref_document(payload, **options)
        except HTTPException as exc:
            with pytest.raises(HTTPException) as raised:
                json_to_xml_document(payload, **options)
            assert raised.value.detail == exc.detail
            continue
        assert json_to_xml_document(payload, **options) == expected
        compared += 1
    assert compared > 50


def test_every_property_name_gets_the_same_element_name() -> None:
    for separator in ("_", ":"):
        options = _JsonToXmlOptions(separator, "", "", True)
        for name in [*_NAMES, "Z9", "a" * 300, "\u0660\u0661", "a\x00b", "\ud800"]:
            assert subject._xml_name(name, options) == _ref_xml_name(name, options)


def test_every_string_gets_the_same_scalar_text() -> None:
    options = _JsonToXmlOptions("_", "", "", True)
    for text in [*_STRINGS, "1", "/", "/Date(1)/", "2026-12-18T10:11:12Z\n", "\u0663"]:
        assert subject._scalar_text(text, options) == _ref_scalar_text(text, options)


def test_a_name_used_at_every_level_is_spelt_once_and_the_same_everywhere() -> None:
    payload = {
        "a b": {"a b": [{"a b": 1, "é": {"a b": None}}, {"é": "x", "a:b": {"a b": True}}], "a:b": 2},
        "é": [1, {"a b": {"é": []}}],
    }
    for separator in ("_", ":"):
        options = {"separator": separator, "namespace_prefix": "", "attribute_block": "", "parse_date": True}
        assert json_to_xml_document(payload, **options) == _ref_document(payload, **options)
