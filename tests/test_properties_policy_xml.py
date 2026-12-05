"""Properties of policy documents: raw expressions, named values and section inheritance.

Each test names the commit that fixed the bug it generalises.
"""

from __future__ import annotations

from html import escape
from xml.etree.ElementTree import Element

import httpx
import pytest
from defusedxml import ElementTree
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st

from app.config import GatewayConfig, NamedValueConfig, RouteConfig
from app.effective_policy import effective_policy_xml
from app.main import create_app
from app.named_values import resolve_named_values_in_text, validate_named_value_references
from app.policy import _resolve_policy_tree_named_values
from app.policy_rawxml import parse_policy_xml

_SLOW = settings(max_examples=25, deadline=None, suppress_health_check=[HealthCheck.too_slow])

# --- 4907ac5: Terraform sends expressions unescaped, and they did not parse ----------

_ATOMS = st.sampled_from(
    [
        "a",
        "1",
        "context.Response != null",
        'context.Variables.GetValueOrDefault<int>("n", 0)',
        'context.Request.Headers.GetValueOrDefault("x", ")")',
        "context.Request.Body.As<string>(preserveContent: true)",
        '"a < b && c"',
        '"("',
        '")"',
        '"}"',
        '"{"',
        '"it\'s"',
        '"q\\"q"',
        "'<'",
        '@"a""b"',
    ]
)
_OPERATORS = st.sampled_from([" && ", " || ", " < ", " > ", " <= ", " == ", " != ", " + ", " & "])


@st.composite
def _raw_expressions(draw: st.DrawFn) -> str:
    atoms = draw(st.lists(_ATOMS, min_size=1, max_size=4))
    body = atoms[0]
    for atom in atoms[1:]:
        body += draw(_OPERATORS) + (f"({atom})" if draw(st.booleans()) else atom)
    return f"@({body})" if draw(st.booleans()) else f"@{{ return {body}; }}"


@given(_raw_expressions(), st.sampled_from(["", " "]))
def test_an_unescaped_expression_is_read_as_it_was_written(expression: str, padding: str) -> None:
    attribute = parse_policy_xml(
        f'<policies><inbound><set-variable name="v" value="{expression}" /></inbound></policies>'
    )
    text = parse_policy_xml(
        f"<policies><inbound><set-header name='h' exists-action='override'><value>{padding}{expression}{padding}</value>"
        "</set-header></inbound></policies>"
    )

    assert attribute.find("inbound/set-variable").attrib == {"name": "v", "value": expression}
    assert text.find("inbound/set-header/value").text == f"{padding}{expression}{padding}"


@given(_raw_expressions(), _raw_expressions())
def test_escaped_and_unescaped_documents_parse_to_the_same_policy(first: str, second: str) -> None:
    def document(render) -> str:
        return (
            f'<policies><inbound><choose><when condition="{render(first)}">'
            f'<set-variable name="v" value="{render(second)}" /></when></choose></inbound>'
            "<backend><forward-request /></backend></policies>"
        )

    escaped = document(lambda expression: escape(expression, quote=True))

    assert ElementTree.tostring(parse_policy_xml(document(str))) == ElementTree.tostring(parse_policy_xml(escaped))
    assert ElementTree.tostring(parse_policy_xml(escaped)) == ElementTree.tostring(ElementTree.fromstring(escaped))


# --- f02e6ca: named values were replaced only inside rendered values ------------------

_NAMES = st.text(alphabet="abcdefgh-", min_size=1, max_size=8).filter(lambda name: name.strip("-") == name)
_PLAIN_VALUES = st.text(alphabet="abcxyz019-_ ", min_size=1, max_size=8)


@st.composite
def _named_value_sets(draw: st.DrawFn) -> dict[str, str]:
    """Some values are themselves references to another name: substitution is one pass and does not nest."""
    names = draw(st.lists(_NAMES, min_size=1, max_size=4, unique=True))
    references = st.sampled_from(names).map(lambda name: f"{{{{{name}}}}}")
    return {name: draw(st.one_of(_PLAIN_VALUES, references)) for name in names}


_NAMED_VALUES = _named_value_sets()
_LITERAL = st.text(alphabet="abc xyz/=:{}", max_size=6).filter(lambda text: "{{" not in text and "}}" not in text)


def _config(named_values: dict[str, str]) -> GatewayConfig:
    return GatewayConfig(
        allow_anonymous=True, named_values={name: NamedValueConfig(value=value) for name, value in named_values.items()}
    )


@st.composite
def _text_with_references(draw: st.DrawFn, names: list[str]) -> tuple[str, list[str]]:
    """Text as a list of pieces, and for each piece the name it refers to (or '')."""
    pieces = draw(st.lists(st.one_of(_LITERAL, st.sampled_from(names).map(lambda name: f"\0{name}")), max_size=6))
    spacing = draw(st.sampled_from(["", " "]))
    text = "".join(f"{{{{{spacing}{piece[1:]}{spacing}}}}}" if piece.startswith("\0") else piece for piece in pieces)
    return text, pieces


@given(st.data())
def test_every_reference_is_replaced_once_and_nothing_else_changes(data: st.DataObject) -> None:
    named_values = data.draw(_NAMED_VALUES)
    text, pieces = data.draw(_text_with_references(sorted(named_values)))
    expected = "".join(named_values[piece[1:]] if piece.startswith("\0") else piece for piece in pieces)
    # Literal pieces side by side must not spell a reference between them.
    assume("{{" not in "".join("" if piece.startswith("\0") else piece for piece in pieces))

    assert resolve_named_values_in_text(text, _config(named_values)) == expected


@given(_NAMED_VALUES, st.lists(_NAMES, max_size=4))
def test_a_policy_is_refused_exactly_when_it_names_a_value_that_does_not_exist(
    named_values: dict[str, str], referenced: list[str]
) -> None:
    text = "<set-body>" + " ".join(f"{{{{{name}}}}}" for name in referenced) + "</set-body>"
    unknown = sorted(set(referenced) - set(named_values))

    if unknown:
        with pytest.raises(ValueError, match="unknown named value") as refusal:
            validate_named_value_references(text, _config(named_values))
        assert all(name in str(refusal.value) for name in unknown)
    else:
        validate_named_value_references(text, _config(named_values))


@st.composite
def _trees(draw: st.DrawFn, depth: int = 2) -> Element:
    element = Element(draw(st.sampled_from(["set-header", "value", "when", "return-response", "set-body"])))
    for name in draw(st.lists(st.sampled_from(["name", "value", "condition", "id"]), max_size=3, unique=True)):
        element.set(name, draw(st.sampled_from(["plain", "{{known}}", "a-{{known}}-b", "{{ known }}"])))
    element.text = draw(st.sampled_from([None, "plain", "{{known}}", "x {{known}} y"]))
    element.tail = draw(st.sampled_from([None, " ", "{{known}}"]))
    if depth:
        for child in draw(st.lists(_trees(depth=depth - 1), max_size=3)):
            element.append(child)
    return element


@given(_trees())
def test_no_attribute_or_text_node_of_a_parsed_policy_keeps_a_reference(root: Element) -> None:
    before = ElementTree.tostring(root, encoding="unicode")

    _resolve_policy_tree_named_values(root, _config({"known": "RESOLVED"}))

    after = ElementTree.tostring(root, encoding="unicode")
    assert "{{" not in after
    assert after == before.replace("{{known}}", "RESOLVED").replace("{{ known }}", "RESOLVED")


_HEADER_NAME = st.text(alphabet="abcdefgh", min_size=1, max_size=6).map(lambda token: f"x-{token}")
_HEADER_VALUE = st.text(alphabet="abcxyz019", min_size=1, max_size=8)


@_SLOW
@given(_HEADER_NAME, _HEADER_VALUE, _HEADER_VALUE)
def test_a_header_named_by_a_named_value_is_sent_under_the_resolved_name(name: str, value: str, query: str) -> None:
    policy = (
        '<policies><inbound><set-header name="{{header-name}}" exists-action="override"><value>{{header-value}}</value>'
        '</set-header><set-query-parameter name="{{header-name}}" exists-action="override"><value>{{query-value}}</value>'
        "</set-query-parameter></inbound><backend><forward-request /></backend></policies>"
    )
    config = GatewayConfig(
        allow_anonymous=True,
        proxy_streaming=False,
        named_values={
            "header-name": NamedValueConfig(value=name),
            "header-value": NamedValueConfig(value=value),
            "query-value": NamedValueConfig(value=query),
        },
        routes=[
            RouteConfig(name="r", path_prefix="/api", upstream_base_url="http://backend.example", policies_xml=policy)
        ],
    )
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200)

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    with TestClient(create_app(config=config, http_client=http_client)) as client:
        assert client.get("/api/resource").status_code == 200

    assert seen[0].headers[name] == value
    assert dict(seen[0].url.params) == {name: query}
    assert not [header for header in seen[0].headers if "{" in header]


# --- f02e6ca: a section left out of a policy dropped its parent's policies ------------

_SECTIONS = ["inbound", "backend", "outbound", "on-error"]
# How one scope writes one section: left out, or its children in order ("base" or "own").
_SECTION_FORMS = st.one_of(st.none(), st.lists(st.sampled_from(["base", "own"]), max_size=3))
_SCOPES = st.lists(st.fixed_dictionaries(dict.fromkeys(_SECTIONS, _SECTION_FORMS)), min_size=1, max_size=4)


def _scope_xml(index: int, forms: dict[str, list[str] | None]) -> str:
    sections = ""
    for name, children in forms.items():
        if children is None:
            continue
        rendered = "".join(
            "<base />" if child == "base" else f'<set-variable name="scope{index}-{position}" value="1" />'
            for position, child in enumerate(children)
        )
        sections += f"<{name}>{rendered}</{name}>"
    return f"<policies>{sections}</policies>"


@given(_SCOPES)
def test_a_section_that_is_left_out_inherits_and_one_that_is_written_decides(
    scopes: list[dict[str, list[str] | None]],
) -> None:
    expected: dict[str, list[str]] = {name: [] for name in _SECTIONS}
    for index, forms in enumerate(scopes):
        for name, children in forms.items():
            if children is None:
                continue
            parent = expected[name]
            expected[name] = [
                marker
                for position, child in enumerate(children)
                for marker in (parent if child == "base" else [f"scope{index}-{position}"])
            ]

    merged = ElementTree.fromstring(
        effective_policy_xml(*[[_scope_xml(index, forms)] for index, forms in enumerate(scopes)])
    )

    assert {name: [child.get("name") for child in merged.find(name)] for name in _SECTIONS} == expected
