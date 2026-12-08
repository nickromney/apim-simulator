"""The xml-to-json and json-to-xml transformation policies.

References:
https://learn.microsoft.com/en-us/azure/api-management/xml-to-json-policy
https://learn.microsoft.com/en-us/azure/api-management/json-to-xml-policy

Microsoft documents the attributes but not the document mapping, so the mapping
is what a live gateway produced on 2026-12-08 (tests/test_live_apim_gateway.py).
docs/XML-JSON-TRANSFORMS.md describes it and lists what was not observed.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from xml.dom.minidom import Element as DomElement
from xml.dom.minidom import Node
from xml.etree.ElementTree import Element
from xml.sax.saxutils import escape, quoteattr

from defusedxml import minidom
from fastapi import HTTPException

from app.policy import PolicyNode, PolicyRequest, PolicyRuntime, _policy_bool, _record_step, render_policy_value

_MESSAGE_SECTIONS = frozenset({"outbound", "on-error"})


def _message(req: PolicyRequest) -> tuple[bytes, str]:
    """The body this section transforms, and its content type."""
    if req.section in _MESSAGE_SECTIONS:
        content_type = req.headers.get("content-type") or req.response_media_type or ""
        return req.response_body, content_type
    return req.body, req.headers.get("content-type") or ""


def _replace_message(req: PolicyRequest, body: bytes, content_type: str) -> None:
    req.headers["content-type"] = content_type
    if req.section in _MESSAGE_SECTIONS:
        req.response_body = body
        req.response_media_type = content_type
    else:
        req.body = body


def _accept_header(req: PolicyRequest) -> str:
    """The client's Accept header; outbound policy sees response headers in req.headers."""
    if req.section in _MESSAGE_SECTIONS:
        original = req.variables.get("_request_headers")
        if isinstance(original, dict):
            return str(original.get("accept") or original.get("Accept") or "")
        return ""
    return req.headers.get("accept") or ""


def _should_convert(
    req: PolicyRequest,
    runtime: PolicyRuntime | None,
    *,
    apply: str,
    consider_accept: str | None,
    source: str,
    target: str,
    content_type: str,
) -> str | None:
    """None when the message should be converted, else the reason it is left alone.

    apply="content-type-<source>" needs a source-format message; with
    consider-accept-header the client must ask for the target format.
    """
    mode = render_policy_value(apply, req, runtime).strip().lower()
    if mode == f"content-type-{source}" and source not in content_type.lower():
        return "content-type"
    if _policy_bool(consider_accept, req, runtime, default=True) and target not in _accept_header(req).lower():
        return "accept-header"
    return None


# --- xml-to-json -------------------------------------------------------------


@dataclass(frozen=True)
class _XmlToJsonNames:
    """How one `kind` spells what JSON has no word for."""

    attribute: str
    text: str
    cdata: str
    wraps_text: bool  # a leaf element is an object holding its text, not the text alone


_DIRECT = _XmlToJsonNames(attribute="@", text="#text", cdata="$cdata_section", wraps_text=False)
_JAVASCRIPT_FRIENDLY = _XmlToJsonNames(attribute="", text="$t", cdata="cdata_section", wraps_text=True)


def _json_name(name: str) -> str:
    return name.replace(":", "$")


def _element_to_json(element: DomElement, names: _XmlToJsonNames, always_array: bool) -> Any:
    result: dict[str, Any] = {names.attribute + _json_name(name): value for name, value in element.attributes.items()}
    children: dict[str, list[Any]] = {}
    for child in element.childNodes:
        if child.nodeType == Node.ELEMENT_NODE:
            name = _json_name(child.tagName)
            children.setdefault(name, []).append(_element_to_json(child, names, always_array))
        elif child.nodeType == Node.CDATA_SECTION_NODE:
            children[names.cdata] = ["".join([*children.get(names.cdata, []), child.data])]
        elif child.nodeType == Node.TEXT_NODE and child.data.strip():
            children[names.text] = ["".join([*children.get(names.text, []), child.data]).strip()]
    if not result and not children:
        return None
    if not result and set(children) == {names.text}:
        text = children[names.text][0]
        return {names.text: text} if names.wraps_text else text
    for name, values in children.items():
        result[name] = values if always_array or len(values) > 1 else values[0]
    return result


def xml_to_json_document(
    xml: bytes, *, kind: str = "direct", always_array_child_elements: bool = False
) -> dict[str, Any]:
    names = _JAVASCRIPT_FRIENDLY if kind == "javascript-friendly" else _DIRECT
    root = minidom.parseString(xml).documentElement
    value = _element_to_json(root, names, always_array_child_elements)
    return {_json_name(root.tagName): [value] if always_array_child_elements else value}


@dataclass(frozen=True)
class XmlToJson(PolicyNode):
    kind: str
    apply_mode: str
    consider_accept_header: str | None = None
    always_array_child_elements: str | None = None

    def apply_policy(self, req: PolicyRequest, runtime: PolicyRuntime | None) -> None:
        body, content_type = _message(req)
        kind = render_policy_value(self.kind, req, runtime).strip().lower()
        if kind not in {"javascript-friendly", "direct"}:
            raise HTTPException(
                status_code=500, detail=f"xml-to-json kind must be javascript-friendly or direct: {kind}"
            )
        skipped = _should_convert(
            req,
            runtime,
            apply=self.apply_mode,
            consider_accept=self.consider_accept_header,
            source="xml",
            target="json",
            content_type=content_type,
        )
        if skipped is None and body.strip():
            always_array = _policy_bool(self.always_array_child_elements, req, runtime, default=False)
            try:
                converted = xml_to_json_document(body, kind=kind, always_array_child_elements=always_array)
            except Exception:  # noqa: BLE001 - any parse failure leaves the message as it was
                skipped = "not-xml"
            else:
                payload = json.dumps(converted, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                _replace_message(req, payload, "application/json")
        _record_step(runtime, "xml-to-json", {"kind": kind, "converted": skipped is None, "skipped": skipped})

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> None:
        self.apply_policy(req, runtime)


# --- json-to-xml -------------------------------------------------------------

_NAME_START = re.compile(r"[A-Za-z_:]")
_NAME_CHAR = re.compile(r"[A-Za-z0-9_.:\-]")


def _xml_name(name: str) -> str:
    """A JSON property as an XML name: each character a name cannot hold becomes `_`."""
    if not name:
        return "_"
    return "".join(
        char if (_NAME_START if index == 0 else _NAME_CHAR).fullmatch(char) else "_" for index, char in enumerate(name)
    )


@dataclass
class _JsonToXmlOptions:
    separator: str
    namespace_prefix: str
    attribute_block: str
    parse_date: bool


_NIL = 'xsi:nil="true" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"'
# What Json.NET reads as a date rather than as text.
_ISO_DATE = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?(Z|[+-]\d\d:?\d\d)?")


def _dotnet_date(text: str) -> str:
    """A date as .NET writes it in its invariant culture, in UTC when it gave an offset: `1/2/2026 1:04:05 AM`."""
    try:
        moment = datetime.fromisoformat(text)
        if moment.tzinfo is not None:
            moment = moment.astimezone(UTC)
    except (ValueError, OverflowError):
        return text
    return f"{moment.month}/{moment.day}/{moment.year:04d} {moment.hour % 12 or 12}:{moment:%M:%S} {'AM' if moment.hour < 12 else 'PM'}"


def _scalar_text(value: Any, options: _JsonToXmlOptions) -> str:
    if isinstance(value, bool):
        return "True" if value else "False"
    if isinstance(value, str) and options.parse_date and _ISO_DATE.fullmatch(value):
        return _dotnet_date(value)
    return "" if value is None else str(value)


def _qualified(name: str, options: _JsonToXmlOptions, prefixes: set[str]) -> str:
    if options.separator and options.separator != ":" and options.separator in name:
        prefix, local = name.split(options.separator, 1)
        if prefix in prefixes:
            return _xml_name(f"{prefix}:{local}")
    return _xml_name(name)


def _split_properties(
    value: dict[str, Any], options: _JsonToXmlOptions, prefixes: set[str]
) -> tuple[list[tuple[str, str]], list[tuple[str, Any]]]:
    attributes: list[tuple[str, str]] = []
    children: list[tuple[str, Any]] = []
    for key, item in value.items():
        if options.namespace_prefix and (
            key == options.namespace_prefix or key.startswith(f"{options.namespace_prefix}:")
        ):
            attributes.append((key, _scalar_text(item, options)))
            if ":" in key:
                prefixes.add(key.split(":", 1)[1])
        elif options.attribute_block and key == options.attribute_block and isinstance(item, dict):
            attributes.extend(
                (_qualified(name, options, prefixes), _scalar_text(v, options)) for name, v in item.items()
            )
        else:
            children.append((key, item))
    return attributes, children


def _json_to_xml(name: str, value: Any, options: _JsonToXmlOptions, prefixes: set[str]) -> str:
    if isinstance(value, list) and value:
        return "".join(_json_to_xml(name, item, options, prefixes) for item in value)
    if not isinstance(value, dict):
        tag = _qualified(name, options, prefixes)
        if value is None:
            return f"<{tag} {_NIL} />"
        text = "" if isinstance(value, list) else _scalar_text(value, options)
        return f"<{tag}>{escape(text)}</{tag}>" if text else f"<{tag} />"
    scoped = set(prefixes)
    attributes, children = _split_properties(value, options, scoped)
    tag = _qualified(name, options, scoped)
    attrs = "".join(f" {attr}={quoteattr(attr_value)}" for attr, attr_value in attributes)
    inner = "".join(_json_to_xml(key, item, options, scoped) for key, item in children)
    return f"<{tag}{attrs}>{inner}</{tag}>" if inner else f"<{tag}{attrs} />"


def json_to_xml_document(
    payload: Any,
    *,
    separator: str = "_",
    namespace_prefix: str = "",
    attribute_block: str = "",
    parse_date: bool = True,
) -> str:
    """The payload inside a `Document` element, whose items are `Array` elements when it is an array.

    Microsoft's SOAP example, which names the namespace and attribute properties,
    shows its one property as the root instead. That was not run on a live gateway.
    """
    options = _JsonToXmlOptions(separator, namespace_prefix, attribute_block, parse_date)
    if (namespace_prefix or attribute_block) and isinstance(payload, dict) and len(payload) == 1:
        ((name, value),) = payload.items()
        if not isinstance(value, list):
            return _json_to_xml(name, value, options, set())
    if isinstance(payload, list):
        payload = {"Array": payload}
    return _json_to_xml("Document", payload, options, set())


@dataclass(frozen=True)
class JsonToXml(PolicyNode):
    apply_mode: str
    consider_accept_header: str | None = None
    parse_date: str | None = None
    namespace_separator: str | None = None
    namespace_prefix: str | None = None
    attribute_block_name: str | None = None

    def apply_policy(self, req: PolicyRequest, runtime: PolicyRuntime | None) -> None:
        body, content_type = _message(req)
        skipped = _should_convert(
            req,
            runtime,
            apply=self.apply_mode,
            consider_accept=self.consider_accept_header,
            source="json",
            target="xml",
            content_type=content_type,
        )
        if skipped is None and body.strip():
            try:
                payload = json.loads(body)
            except ValueError:
                skipped = "not-json"
                self._refuse_request_body(req)
            else:
                xml = json_to_xml_document(
                    payload,
                    separator=_optional(self.namespace_separator, req, runtime, default="_"),
                    namespace_prefix=_optional(self.namespace_prefix, req, runtime),
                    attribute_block=_optional(self.attribute_block_name, req, runtime),
                    parse_date=(self.parse_date or "true").lower() == "true",
                )
                # A live gateway starts the document with a byte order mark.
                _replace_message(req, xml.encode("utf-8-sig"), "application/xml")
        _record_step(runtime, "json-to-xml", {"converted": skipped is None, "skipped": skipped})

    @staticmethod
    def _refuse_request_body(req: PolicyRequest) -> None:
        """A live gateway converts the request body as it forwards it, and fails the call there."""
        if req.section in _MESSAGE_SECTIONS:
            return
        req.headers["content-type"] = "application/xml"
        # Tied to this body: a later policy that replaces the body leaves something the gateway can send.
        req.variables["_forward_body_error"] = ("Invalid JSON.", req.body)

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> None:
        self.apply_policy(req, runtime)


def _optional(value: str | None, req: PolicyRequest, runtime: PolicyRuntime | None, *, default: str = "") -> str:
    return render_policy_value(value, req, runtime) if value is not None else default


# --- parsing -----------------------------------------------------------------


def _check_attributes(element: Element, allowed: set[str], required: set[str]) -> None:
    unknown = set(element.attrib) - allowed - {"id"}
    if unknown:
        raise HTTPException(
            status_code=500, detail=f"{element.tag} unsupported attributes: {', '.join(sorted(unknown))}"
        )
    missing = sorted(name for name in required if not (element.attrib.get(name) or "").strip())
    if missing:
        raise HTTPException(status_code=500, detail=f"{element.tag} requires {', '.join(missing)}")
    if list(element):
        raise HTTPException(status_code=500, detail=f"{element.tag} does not allow child elements")


def _parse_xml_to_json(element: Element) -> PolicyNode:
    _check_attributes(
        element, {"kind", "apply", "consider-accept-header", "always-array-child-elements"}, {"kind", "apply"}
    )
    apply = element.attrib["apply"]
    if not apply.startswith("@") and apply.lower() not in {"always", "content-type-xml"}:
        raise HTTPException(status_code=500, detail="xml-to-json apply must be always or content-type-xml")
    return XmlToJson(
        kind=element.attrib["kind"],
        apply_mode=apply,
        consider_accept_header=element.attrib.get("consider-accept-header"),
        always_array_child_elements=element.attrib.get("always-array-child-elements"),
    )


def _parse_json_to_xml(element: Element) -> PolicyNode:
    _check_attributes(
        element,
        {
            "apply",
            "consider-accept-header",
            "parse-date",
            "namespace-separator",
            "namespace-prefix",
            "attribute-block-name",
        },
        {"apply"},
    )
    apply = element.attrib["apply"]
    if not apply.startswith("@") and apply.lower() not in {"always", "content-type-json"}:
        raise HTTPException(status_code=500, detail="json-to-xml apply must be always or content-type-json")
    parse_date = element.attrib.get("parse-date")
    if parse_date is not None and parse_date.lower() not in {"true", "false"}:
        # Policy expressions are not allowed for parse-date.
        raise HTTPException(status_code=500, detail="json-to-xml parse-date must be true or false")
    return JsonToXml(
        apply_mode=apply,
        consider_accept_header=element.attrib.get("consider-accept-header"),
        parse_date=parse_date,
        namespace_separator=element.attrib.get("namespace-separator"),
        namespace_prefix=element.attrib.get("namespace-prefix"),
        attribute_block_name=element.attrib.get("attribute-block-name"),
    )


def parse_xml_json_policy(element: Element) -> PolicyNode | None:
    parser = {"xml-to-json": _parse_xml_to_json, "json-to-xml": _parse_json_to_xml}.get(element.tag)
    return parser(element) if parser else None
