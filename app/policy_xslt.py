"""xsl-transform, as a live gateway ran it on 2026-12-11.

https://learn.microsoft.com/en-us/azure/api-management/xsl-transform-policy
The stylesheet runs as XSLT 1.0 (libxslt here, XslCompiledTransform on Azure).
What the live service did:

- The body is transformed whatever its Content-Type, and the Content-Type
  is left as it was.
- The output is UTF-8 and starts with a byte order mark, in every method.
- Method xml writes `<?xml version="1.0" encoding="utf-8"?>` with the content
  on the same line, unless `omit-xml-declaration="yes"`; an empty element is
  `<a />`; `indent="yes"` breaks lines with CRLF and indents two spaces.
- Method html writes no declaration, indents block elements and writes
  `<br>` without a closing tag.
- `<parameter name="p">` sets the stylesheet's `$p`; its value may be an expression.
- `document()` and XSLT 2.0 functions fail at run time; a body that is not
  XML fails with the .NET parser's message.

The position in a document() failure is worked out from Azure's indented copy
of the policy. Not reproduced: .NET's META element in an HTML head;
`msxsl:script` is unsupported.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from xml.etree.ElementTree import Element, tostring

import lxml.etree as etree
from fastapi import HTTPException

from app.policy_model import PolicyNode, PolicyRequest, PolicyRuntime
from app.policy_rawxml import RAW_STYLESHEET
from app.policy_values import _record_step, render_policy_value

XSL_NAMESPACE = "http://www.w3.org/1999/XSL/Transform"
MSXSL_NAMESPACE = "urn:schemas-microsoft-com:xslt"
_BOM = b"\xef\xbb\xbf"

# XPath 1.0 and XSLT 1.0 functions; anything else is unknown to XslCompiledTransform.
_KNOWN_FUNCTIONS = frozenset(
    "last position count id local-name namespace-uri name string concat starts-with contains substring-before "
    "substring-after substring string-length normalize-space translate boolean not true false lang number sum "
    "floor ceiling round document key format-number current unparsed-entity-uri generate-id system-property "
    "element-available function-available node text comment processing-instruction".split()
)
_FUNCTION_CALL = re.compile(r"(?<![\w$.:-])([A-Za-z_][\w.-]*)\s*\(")
_HTML_VOID = frozenset("area base br col embed hr img input link meta param source track wbr".split())
_HTML_BLOCK = frozenset(
    "html head body title meta link script style div p table thead tbody tfoot tr td th caption ul ol li dl dt dd "
    "h1 h2 h3 h4 h5 h6 form fieldset pre blockquote address center hr noscript iframe object".split()
)


def _failure(message: str) -> HTTPException:
    return HTTPException(status_code=500, detail=message)


@dataclass(frozen=True)
class XslTransform(PolicyNode):
    stylesheet: str
    parameters: tuple[tuple[str, str], ...] = ()

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> None:
        response = req.section in {"outbound", "on-error"}
        source = req.response_body if response else req.body
        document = _input_document(source, response=response)
        transform = _compile(self.stylesheet)
        values = {
            name: etree.XSLT.strparam(render_policy_value(value, req, runtime)) for name, value in self.parameters
        }
        try:
            result = transform(document, **values)  # ty: ignore[invalid-argument-type] - lxml-stubs types **kwargs against profile_run
        except etree.XSLTApplyError as exc:
            raise _failure(_apply_failure(transform, self.stylesheet)) from exc
        output = _BOM + _serialise(result, _output_settings(self.stylesheet)).encode("utf-8")
        if response:
            req.response_body = output
        else:
            req.body = output
        _record_step(runtime, "xsl-transform", {"length": len(output)})


def _compile(stylesheet: str) -> etree.XSLT:
    parser = etree.XMLParser(resolve_entities=False, no_network=True)
    return etree.XSLT(
        etree.fromstring(stylesheet.encode("utf-8"), parser),
        access_control=etree.XSLTAccessControl.DENY_ALL,  # ty: ignore[missing-attribute] - lxml-stubs 0.5.1 lacks DENY_ALL
    )


def _input_document(source: bytes, *, response: bool) -> etree._Element:
    text = source.removeprefix(_BOM)
    stripped = text.lstrip()
    if not stripped:
        # As recorded: inbound and outbound reported an empty body differently.
        detail = "Data at the root level is invalid. Line 1, position 1." if response else "Root element is missing."
        raise _failure(f"Invalid Xml passed to transform: {detail}")
    if not stripped.startswith(b"<"):
        line = text[: len(text) - len(stripped)].count(b"\n") + 1
        position = len(text) - len(stripped) - (text.rfind(b"\n", 0, len(text) - len(stripped)) + 1) + 1
        raise _failure(
            f"Invalid Xml passed to transform: Data at the root level is invalid. Line {line}, position {position}."
        )
    try:
        return etree.fromstring(text, etree.XMLParser(resolve_entities=False, no_network=True))
    except etree.XMLSyntaxError as exc:
        raise _failure(f"Invalid Xml passed to transform: {exc.msg}") from exc


def _apply_failure(transform: etree.XSLT, stylesheet: str) -> str:
    messages = " ".join(entry.message for entry in transform.error_log)  # ty: ignore[missing-attribute] - lxml-stubs 0.5.1 lacks XSLT.error_log
    if "read rights" in messages or "file read" in messages.lower():
        return (
            "Transform failed: Execution of the 'document()' function was prohibited. "
            "Use the XsltSettings.EnableDocumentFunction property to enable it."
            f" An error occurred at , {_formatted_position(stylesheet, 'document(')}."
        )
    if "Unregistered function" in messages:
        unknown = next(
            (
                name
                for name in _FUNCTION_CALL.findall(" ".join(_expressions(stylesheet)))
                if name not in _KNOWN_FUNCTIONS
            ),
            None,
        )
        if unknown is not None:
            return f"Transform failed: '{unknown}()' is an unknown XSLT function."
    return f"Transform failed: {messages or 'the stylesheet could not be applied'}"


def _formatted_position(stylesheet: str, needle: str) -> str:
    """(line, column) of the first element using `needle`, as Azure stores the stylesheet.

    Azure keeps a saved policy indented, one element a line and two spaces a level;
    a live gateway reported `(4, 7)` for an <xsl:value-of> three levels down (2026-12-11).
    """
    root = etree.fromstring(stylesheet.encode("utf-8"), etree.XMLParser(resolve_entities=False, no_network=True))
    line = 0
    for element in root.iter():
        if not isinstance(element.tag, str):
            continue
        line += 1
        if any(needle in value for value in element.attrib.values()):
            depth = sum(1 for _ in element.iterancestors())
            return f"({line}, {2 * depth + 1})"
    return "(1, 1)"


def _expressions(stylesheet: str) -> list[str]:
    """The XPath in select, test, match, use and value attributes, and in attribute value templates."""
    return re.findall(r'(?:select|test|match|use|value|count|from)="([^"]*)"', stylesheet) + re.findall(
        r"\{([^{}]*)\}", stylesheet
    )


@dataclass(frozen=True)
class _Output:
    method: str
    omit_declaration: bool
    indent: bool
    encoding: str


def _output_settings(stylesheet: str) -> _Output:
    root = etree.fromstring(stylesheet.encode("utf-8"), etree.XMLParser(resolve_entities=False, no_network=True))
    output = root.find(f"{{{XSL_NAMESPACE}}}output")
    attributes = dict(output.attrib) if output is not None else {}
    method = (attributes.get("method") or "xml").strip().lower()
    default_indent = "yes" if method == "html" else "no"
    return _Output(
        method=method,
        omit_declaration=(attributes.get("omit-xml-declaration") or "no").strip() == "yes",
        indent=(attributes.get("indent") or default_indent).strip() == "yes",
        encoding=(attributes.get("encoding") or "utf-8").strip(),
    )


def _serialise(result: etree._XSLTResultTree, output: _Output) -> str:
    root = result.getroot()
    if output.method == "text" or root is None:
        return str(result)
    if output.method == "html":
        return _html(root, output.indent, 0)
    declaration = "" if output.omit_declaration else f'<?xml version="1.0" encoding="{output.encoding}"?>'
    if output.indent and declaration:
        declaration += "\r\n"
    return declaration + _xml(root, output.indent, 0, {})


def _escape_text(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _escape_attribute(text: str) -> str:
    return _escape_text(text).replace('"', "&quot;")


def _qualified(name: str, nsmap: dict[str | None, str]) -> str:
    if not name.startswith("{"):
        return name
    namespace, local = name[1:].split("}", 1)
    prefix = next((key for key, value in nsmap.items() if value == namespace and key is not None), None)
    return f"{prefix}:{local}" if prefix else local


def _node(element: etree._Element) -> str:
    """A comment or processing instruction in the result."""
    if isinstance(element, etree._Comment):
        return f"<!--{element.text or ''}-->"
    if isinstance(element, etree._ProcessingInstruction):
        return f"<?{element.target} {element.text or ''}?>"
    return ""


def _start_tag(element: etree._Element, nsmap: dict[str | None, str], parent_nsmap: dict[str | None, str]) -> str:
    parts = [f"<{_qualified(element.tag, nsmap)}"]
    for prefix, uri in nsmap.items():
        if parent_nsmap.get(prefix) != uri:
            parts.append(
                f' xmlns:{prefix}="{_escape_attribute(uri)}"' if prefix else f' xmlns="{_escape_attribute(uri)}"'
            )
    parts.extend(f' {_qualified(name, nsmap)}="{_escape_attribute(value)}"' for name, value in element.attrib.items())
    return "".join(parts)


def _xml(element: etree._Element, indent: bool, depth: int, parent_nsmap: dict[str | None, str]) -> str:
    if not isinstance(element.tag, str):
        return _node(element)
    nsmap = dict(element.nsmap)
    start = _start_tag(element, nsmap, parent_nsmap)
    children = list(element)
    if not children and not element.text:
        return start + " />"
    # Mixed content stays on one line, as XmlWriter keeps it.
    mixed = bool((element.text or "").strip()) or any((child.tail or "").strip() for child in children)
    breaks = indent and not mixed
    parts = [start, ">", _escape_text(element.text or "")]
    for child in children:
        if breaks:
            parts.append("\r\n" + "  " * (depth + 1))
        parts.append(_xml(child, indent, depth + 1, nsmap))
        if not breaks:
            parts.append(_escape_text(child.tail or ""))
    if breaks and children:
        parts.append("\r\n" + "  " * depth)
    parts.append(f"</{_qualified(element.tag, nsmap)}>")
    return "".join(parts)


def _html(element: etree._Element, indent: bool, depth: int) -> str:
    if not isinstance(element.tag, str):
        return f"<!--{element.text or ''}-->" if isinstance(element, etree._Comment) else ""
    name = etree.QName(element).localname
    attributes = "".join(
        f' {etree.QName(key).localname}="{_escape_attribute(value)}"' for key, value in element.attrib.items()
    )
    if name.lower() in _HTML_VOID:
        return f"<{name}{attributes}>"
    parts = [f"<{name}{attributes}>"]
    parts.append(_escape_text(element.text or ""))
    broke = False
    for child in element:
        block = isinstance(child.tag, str) and etree.QName(child).localname.lower() in _HTML_BLOCK
        if indent and block:
            parts.append("\r\n" + "  " * (depth + 1))
            broke = True
        parts.append(_html(child, indent, depth + 1))
        parts.append(_escape_text(child.tail or ""))
    if broke:
        parts.append("\r\n" + "  " * depth)
    parts.append(f"</{name}>")
    return "".join(parts)


def _parts(element: Element) -> tuple[list[tuple[str, str]], Element]:
    parameters: list[tuple[str, str]] = []
    stylesheets = []
    for child in element:
        if child.tag == "parameter":
            name = (child.attrib.get("name") or "").strip()
            if not name:
                raise HTTPException(status_code=500, detail="xsl-transform parameter requires name")
            parameters.append((name, child.text or ""))
        elif child.tag in {f"{{{XSL_NAMESPACE}}}stylesheet", f"{{{XSL_NAMESPACE}}}transform"}:
            stylesheets.append(child)
    if len(stylesheets) != 1:
        raise HTTPException(status_code=500, detail="xsl-transform requires one xsl:stylesheet")
    script = stylesheets[0].find(f".//{{{MSXSL_NAMESPACE}}}script")
    if script is not None:
        raise _script_refusal(script, element)
    return parameters, stylesheets[0]


def _script_refusal(script: Element, element: Element) -> HTTPException:
    prefix = (script.attrib.get("implements-prefix") or "").strip()
    source = element.attrib.get(RAW_STYLESHEET) or ""
    if prefix and source and f"xmlns:{prefix}=" not in source:
        # As a live service refused it at save (2026-12-11).
        return HTTPException(
            status_code=500,
            detail=(
                "Error in element 'xsl-transform': XSL Transform cannot be compiled due to the error : "
                f"Prefix '{prefix}' is not defined."
            ),
        )
    return HTTPException(status_code=500, detail="xsl-transform msxsl:script is unsupported")


def _compiled_source(source: str | None, rewritten: str) -> str:
    """The source as written when it compiles alone, else the stylesheet as ElementTree writes it.

    The source keeps prefixes XPath needs; a namespace declared outside it does not parse alone.
    """
    if source:
        try:
            _compile(source)
            return source
        except etree.XMLSyntaxError:
            pass
    _compile(rewritten)
    return rewritten


def parse_xsl_transform(element: Element) -> XslTransform:
    parameters, stylesheet_element = _parts(element)
    rewritten = tostring(stylesheet_element, encoding="unicode")
    try:
        stylesheet = _compiled_source(element.attrib.get(RAW_STYLESHEET), rewritten)
    except (etree.XSLTParseError, etree.XMLSyntaxError) as exc:
        message = str(exc).strip() or "the stylesheet is not valid XSLT"
        raise HTTPException(
            status_code=500,
            detail=f"Error in element 'xsl-transform': XSL Transform cannot be compiled due to the error : {message}",
        ) from exc
    return XslTransform(stylesheet=stylesheet, parameters=tuple(parameters))
