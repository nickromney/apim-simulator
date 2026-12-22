"""The xml-to-json and json-to-xml transformation policies.

References:
https://learn.microsoft.com/en-us/azure/api-management/xml-to-json-policy
https://learn.microsoft.com/en-us/azure/api-management/json-to-xml-policy

Microsoft documents the attributes but not the document mapping, so the mapping
is what a live gateway produced on 2026-12-08 (tests/test_live_apim_gateway.py)
and 2026-12-11 (tests/test_live_apim_batch1.py).
docs/XML-JSON-TRANSFORMS.md describes it and lists what was not observed.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from xml.dom.minidom import Element as DomElement
from xml.dom.minidom import Node
from xml.etree.ElementTree import Element
from xml.parsers import expat
from xml.sax.saxutils import escape, quoteattr

from defusedxml import minidom
from fastapi import HTTPException

from app.policy import PolicyNode, PolicyRequest, PolicyRuntime, _policy_bool, _record_step, render_policy_value
from app.policy_values import _reject_unknown_attributes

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
    return _collapsed(result, children, names, always_array)


def _collapsed(
    result: dict[str, Any], children: dict[str, list[Any]], names: _XmlToJsonNames, always_array: bool
) -> Any:
    """The element's attributes and children as one value: null, bare text, or an object."""
    if not result and not children:
        return None
    if not result and set(children) == {names.text}:
        text = children[names.text][0]
        return {names.text: text} if names.wraps_text else text
    for name, values in children.items():
        result[name] = values if always_array or len(values) > 1 else values[0]
    return result


class _NeedsMinidom(Exception):
    """The fast reader met something only the full DOM reader is known to treat the same way."""


# A deeper document goes to the recursive reader, whose RecursionError (a skipped "not-xml") depends on the
# stack it is called from; the fast reader has no recursion to run out of.
_FAST_MAX_DEPTH = 50


class _Frame:
    """One open element: its attributes and children as `_element_to_json` collects them."""

    __slots__ = ("cdata", "children", "result", "text")

    def __init__(self, result: dict[str, Any]) -> None:
        self.result = result
        self.children: dict[str, list[Any]] = {}
        self.text: str | None = None  # the text node being read
        self.cdata: str | None = None  # the CDATA node being read


def _add_text(frame: _Frame, names: _XmlToJsonNames) -> None:
    text = frame.text
    frame.text = None
    if text is not None and text.strip():
        frame.children[names.text] = ["".join([*frame.children.get(names.text, []), text]).strip()]


def _add_cdata(frame: _Frame, names: _XmlToJsonNames) -> None:
    data = frame.cdata
    frame.cdata = None
    if data is not None:
        frame.children[names.cdata] = ["".join([*frame.children.get(names.cdata, []), data])]


def _close_frame(frame: _Frame, names: _XmlToJsonNames, always_array: bool) -> Any:
    result, children = frame.result, frame.children
    if not result and not children:
        return None
    if not result and len(children) == 1 and names.text in children:
        text = children[names.text][0]
        return {names.text: text} if names.wraps_text else text
    for name, values in children.items():
        result[name] = values if always_array or len(values) > 1 else values[0]
    return result


def _finish(frame: _Frame, names: _XmlToJsonNames, always_array: bool) -> Any:
    """The value of an element that has just ended: what `interrupt` then `_close_frame` make of its frame.

    An element holding only text (no attributes, no children, no CDATA) is by far the commonest, and is its
    stripped text, or nothing when that is blank; everything else takes the general route.
    """
    text = frame.text
    if text is not None and frame.cdata is None and not frame.children and not frame.result:
        text = text.strip()
        if not text:
            return None
        return {names.text: text} if names.wraps_text else text
    if text is not None:
        _add_text(frame, names)
    if frame.cdata is not None:
        _add_cdata(frame, names)
    return _close_frame(frame, names, always_array)


def _end_of_previous_node(frame: _Frame, names: _XmlToJsonNames) -> None:
    """A child element starts: the text or CDATA node before it is complete."""
    if frame.text is not None:
        _add_text(frame, names)
    if frame.cdata is not None:
        _add_cdata(frame, names)


class _FastReader:
    """Reads a document from expat's events into what `_element_to_json` builds from the DOM.

    It follows what xml.dom.expatbuilder does to the events: adjacent character data is one text node,
    each CDATA section is its own node, and a comment or processing instruction ends a text node. It
    raises _NeedsMinidom for anything with a namespace prefix or declaration, a DOCTYPE, or deep nesting;
    _NamespacedFastReader takes the namespaces.
    A well-formed document without those reads the same either way.
    """

    def __init__(self, names: _XmlToJsonNames, always_array: bool) -> None:
        self.names = names
        self.always_array = always_array
        self.stack: list[_Frame] = []
        self.done: list[tuple[str, Any]] = []
        self.in_cdata = False

    def read(self, xml: bytes) -> dict[str, Any]:
        parser = expat.ParserCreate()
        parser.buffer_text = True
        parser.ordered_attributes = True
        parser.specified_attributes = True
        parser.StartElementHandler = self.start
        parser.EndElementHandler = self.end
        parser.CharacterDataHandler = self.characters
        parser.StartCdataSectionHandler = self.start_cdata
        parser.EndCdataSectionHandler = self.end_cdata
        parser.CommentHandler = self.interrupt
        parser.ProcessingInstructionHandler = self.interrupt
        parser.StartDoctypeDeclHandler = self.refuse
        parser.Parse(xml, True)
        ((tag, value),) = self.done
        return {tag: [value] if self.always_array else value}

    def start(self, name: str, attributes: list[str]) -> None:
        if ":" in name or len(self.stack) >= _FAST_MAX_DEPTH:
            raise _NeedsMinidom
        result: dict[str, Any] = {}
        for index in range(0, len(attributes), 2):
            attribute = attributes[index]
            if ":" in attribute or attribute.startswith("xmlns"):
                raise _NeedsMinidom
            result[self.names.attribute + attribute] = attributes[index + 1]
        if self.stack:
            _end_of_previous_node(self.stack[-1], self.names)
        self.stack.append(_Frame(result))

    def end(self, name: str) -> None:
        frame = self.stack.pop()
        value = _finish(frame, self.names, self.always_array)
        if self.stack:
            self.stack[-1].children.setdefault(name, []).append(value)
        else:
            self.done.append((name, value))

    def characters(self, data: str) -> None:
        frame = self.stack[-1]
        if not self.in_cdata:
            frame.text = data if frame.text is None else frame.text + data
            return
        if frame.cdata is None:
            _add_text(frame, self.names)
        frame.cdata = data if frame.cdata is None else frame.cdata + data

    def start_cdata(self) -> None:
        self.in_cdata = True

    def end_cdata(self) -> None:
        self.in_cdata = False
        # An empty section makes no node, so text on either side of it stays one node.
        _add_cdata(self.stack[-1], self.names)

    def interrupt(self, *_ignored: str) -> None:
        """A node ends here: a child element, a comment, a processing instruction, a section or the element."""
        if self.stack:
            _add_text(self.stack[-1], self.names)
            _add_cdata(self.stack[-1], self.names)

    def refuse(self, *_ignored: Any) -> None:
        raise _NeedsMinidom


class _NamespacedFastReader(_FastReader):
    """The same events from a namespace-aware parser, set up as the DOM's expat builder sets it up.

    A prefixed element is spelled `prefix:local`, as the DOM spells it, and each namespace declaration is an
    `xmlns` or `xmlns:prefix` attribute placed before the element's own attributes, in declaration order.
    A parse error is left to the DOM reader, which raises it. This costs more per element than the plain
    reader, so `xml_to_json_document` uses it only for a document that mentions `xmlns`.
    """

    def __init__(self, names: _XmlToJsonNames, always_array: bool) -> None:
        super().__init__(names, always_array)
        self.declared: list[tuple[str | None, str | None]] = []
        self.element_names: dict[str, str] = {}
        self.attribute_names: dict[str, str] = {}

    def read(self, xml: bytes) -> dict[str, Any]:
        parser = expat.ParserCreate(namespace_separator=" ")
        parser.namespace_prefixes = True
        parser.buffer_text = True
        parser.ordered_attributes = True
        parser.specified_attributes = True
        parser.StartElementHandler = self.start
        parser.EndElementHandler = self.end
        parser.CharacterDataHandler = self.characters
        parser.StartCdataSectionHandler = self.start_cdata
        parser.EndCdataSectionHandler = self.end_cdata
        parser.CommentHandler = self.interrupt
        parser.ProcessingInstructionHandler = self.interrupt
        parser.StartDoctypeDeclHandler = self.refuse
        parser.StartNamespaceDeclHandler = self.declare
        parser.Parse(xml, True)
        ((tag, value),) = self.done
        return {tag: [value] if self.always_array else value}

    @staticmethod
    def _json_name(name: str) -> str:
        """The `_json_name` of the qualified name the DOM builder gives an expat name: "uri local prefix"."""
        parts = name.split(" ")
        if len(parts) == 3:
            return f"{parts[2]}${parts[1]}"
        if len(parts) == 2:
            return parts[1]
        if len(parts) == 1:
            return name
        raise _NeedsMinidom

    def declare(self, prefix: str | None, uri: str | None) -> None:
        self.declared.append((prefix, uri))

    def start(self, name: str, attributes: list[str]) -> None:
        if len(self.stack) >= _FAST_MAX_DEPTH:
            raise _NeedsMinidom
        result: dict[str, Any] = {}
        prefix_of = self.names.attribute
        if self.declared:
            for prefix, uri in self.declared:
                result[f"{prefix_of}xmlns${prefix}" if prefix else f"{prefix_of}xmlns"] = uri
            self.declared.clear()
        attribute_names = self.attribute_names
        for index in range(0, len(attributes), 2):
            attribute = attributes[index]
            key = attribute_names.get(attribute)
            if key is None:
                key = attribute_names[attribute] = prefix_of + self._json_name(attribute)
            result[key] = attributes[index + 1]
        if self.stack:
            _end_of_previous_node(self.stack[-1], self.names)
        self.stack.append(_Frame(result))

    def end(self, name: str) -> None:
        frame = self.stack.pop()
        value = _finish(frame, self.names, self.always_array)
        key = self.element_names.get(name)
        if key is None:
            key = self.element_names[name] = self._json_name(name)
        if self.stack:
            self.stack[-1].children.setdefault(key, []).append(value)
        else:
            self.done.append((key, value))


def xml_to_json_document(
    xml: bytes, *, kind: str = "direct", always_array_child_elements: bool = False
) -> dict[str, Any]:
    names = _JAVASCRIPT_FRIENDLY if kind == "javascript-friendly" else _DIRECT
    try:
        # A document that never says `xmlns` has no declarations, so a colon in a name is for the DOM reader.
        reader = _NamespacedFastReader if b"xmlns" in xml else _FastReader
        return reader(names, always_array_child_elements).read(xml)
    except Exception:  # noqa: BLE001 - whatever the fast reader cannot vouch for, the DOM reader decides
        pass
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
# A name every character of which is already allowed: the first one a name start, the rest name characters.
_WHOLE_NAME = re.compile(r"[A-Za-z_:][A-Za-z0-9_.:\-]*")


def _xml_name(name: str, options: _JsonToXmlOptions) -> str:
    """A JSON property as an XML name: each character a name cannot hold becomes `_`.

    A colon is kept only when it is the namespace separator. The default
    separator, `_`, joins no prefix to a name on a live gateway (2026-12-11).
    """
    if not name:
        return "_"
    kept = (
        name
        if _WHOLE_NAME.fullmatch(name)
        else "".join(
            char if (_NAME_START if index == 0 else _NAME_CHAR).fullmatch(char) else "_"
            for index, char in enumerate(name)
        )
    )
    return kept if options.separator == ":" else kept.replace(":", "_")


@dataclass
class _JsonToXmlOptions:
    separator: str
    namespace_prefix: str
    attribute_block: str
    parse_date: bool
    # Each JSON name this document has used, as `_xml_name` spells it. The options belong to one conversion, so
    # the table lives as long as that document and holds at most one entry per distinct name in it.
    names: dict[str, str] = field(default_factory=dict)


_NIL = 'xsi:nil="true" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"'
# What Json.NET reads as a date rather than as text.
_ISO_DATE = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?(Z|[+-]\d\d:?\d\d)?")
_EPOCH_DATE = re.compile(r"/Date\((-?\d+)\)/")


def _dotnet_date(text: str) -> str:
    """A date as .NET writes it in its invariant culture, in UTC when it gave an offset: `1/2/2026 1:04:05 AM`."""
    epoch = _EPOCH_DATE.fullmatch(text)
    try:
        moment = (
            datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=int(epoch.group(1)))
            if epoch
            else datetime.fromisoformat(text)
        )
        if moment.tzinfo is not None:
            moment = moment.astimezone(UTC)
    except (ValueError, OverflowError):
        return text
    return f"{moment.month}/{moment.day}/{moment.year:04d} {moment.hour % 12 or 12}:{moment:%M:%S} {'AM' if moment.hour < 12 else 'PM'}"


def _scalar_text(value: Any, options: _JsonToXmlOptions) -> str:
    if isinstance(value, bool):
        return "True" if value else "False"
    # Both patterns start with a digit (\d) or with a slash: anything else cannot be a date.
    if (
        isinstance(value, str)
        and options.parse_date
        and value
        and (value[0].isdigit() or value[0] == "/")
        and (_ISO_DATE.fullmatch(value) or _EPOCH_DATE.fullmatch(value))
    ):
        return _dotnet_date(value)
    return "" if value is None else str(value)


def _namespace_declaration(key: str, options: _JsonToXmlOptions) -> str | None:
    """The prefix a property declares, "" for the default namespace, or None when it is an ordinary property.

    With `:` as the separator `xmlns:a` declares `a`. Whatever else joins the two parts
    stays in the prefix as `_`, so `xmlns_a`, and `xmlns:a` under the default separator, declare `_a`.
    """
    marker = options.namespace_prefix
    if not marker or not key.startswith(marker):
        return None
    rest = key[len(marker) :]
    if not rest:
        return ""
    if options.separator == ":" and rest.startswith(":"):
        return _xml_name(rest[1:], options)
    return _xml_name(rest, options) if not rest[0].isalnum() else None


@dataclass
class _XmlParts:
    """One JSON object, sorted into what its element is written from."""

    attributes: list[tuple[str, str]]
    namespaces: dict[str, str]
    children: list[tuple[str, Any]]


def _split_properties(value: dict[str, Any], options: _JsonToXmlOptions) -> _XmlParts:
    parts = _XmlParts([], {}, [])
    for key, item in value.items():
        prefix = _namespace_declaration(key, options) if options.namespace_prefix else None
        if prefix is not None:
            parts.namespaces[prefix] = _scalar_text(item, options)
        elif options.attribute_block and key == options.attribute_block and isinstance(item, dict):
            for name, attribute in item.items():
                if attribute is None or isinstance(attribute, (dict, list)):
                    # A live gateway fails the call (2026-12-11).
                    raise HTTPException(status_code=500, detail=f"json-to-xml attribute {name} must be a single value")
                parts.attributes.append((_xml_name(name, options), _scalar_text(attribute, options)))
        else:
            parts.children.append((key, item))
    return parts


def _namespace_attributes(tag: str, namespaces: dict[str, str]) -> list[tuple[str, str]]:
    """Declarations as a live gateway orders them: the one the element's own name uses comes last."""
    own = tag.partition(":")[0] if ":" in tag else ""
    ordered = sorted(namespaces.items(), key=lambda item: item[0] == own)
    return [(f"xmlns:{prefix}" if prefix else "xmlns", uri) for prefix, uri in ordered]


def _json_to_xml(name: str, value: Any, options: _JsonToXmlOptions, default_namespace: str = "") -> str:
    if isinstance(value, list) and value:
        return "".join(_json_to_xml(name, item, options, default_namespace) for item in value)
    tag = options.names.get(name)
    if tag is None:
        tag = options.names[name] = _xml_name(name, options)
    if not isinstance(value, dict):
        # No properties to sort: the only thing an element can gain is the empty default namespace.
        attrs = ' xmlns=""' if default_namespace and ":" not in tag else ""
        if value is None:
            return f"<{tag} {_NIL}{attrs} />"
        inner = "" if isinstance(value, list) else escape(_scalar_text(value, options))
        return f"<{tag}{attrs}>{inner}</{tag}>" if inner else f"<{tag}{attrs} />"
    parts = _split_properties(value, options)
    if ":" not in tag and default_namespace and "" not in parts.namespaces:
        # A name with no prefix is in no namespace, which has to be said inside a default one.
        parts.namespaces[""] = ""
    default_namespace = parts.namespaces.get("", default_namespace)
    written = [*parts.attributes, *_namespace_attributes(tag, parts.namespaces)]
    attrs = "".join(f" {attr}={quoteattr(attr_value)}" for attr, attr_value in written)
    inner = "".join(_json_to_xml(key, item, options, default_namespace) for key, item in parts.children)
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

    Naming the namespace or the attribute property removes the `Document`
    element: each property of the payload is then written at the top level, even
    when there are several, as a live gateway does (2026-12-11).
    """
    options = _JsonToXmlOptions(separator, namespace_prefix, attribute_block, parse_date)
    if (namespace_prefix or attribute_block) and isinstance(payload, dict):
        children = _split_properties(payload, options).children
        return "".join(_json_to_xml(name, value, options) for name, value in children)
    if isinstance(payload, list):
        payload = {"Array": payload}
    return _json_to_xml("Document", payload, options)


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
    _reject_unknown_attributes(element, allowed | {"id"}, element.tag)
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
