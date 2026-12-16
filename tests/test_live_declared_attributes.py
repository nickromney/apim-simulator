"""Which attributes a live APIM declares on each policy element, recorded on 2026-12-15.

Each row of the fixture is one element, every attribute tried on it, and the ones Azure said it does
not declare. `zz` was tried on them all.
"""

from __future__ import annotations

import json
from pathlib import Path
from xml.etree import ElementTree

import pytest
from fastapi import HTTPException

from app.policy_attributes import undeclared_attribute_refusal
from app.policy_catalogue import CATALOGUE
from app.policy_parser import parse_policies_xml

FIXTURE = Path(__file__).parent / "fixtures" / "azure_declared_attributes_2026-12-15.json"
ROWS = json.loads(FIXTURE.read_text())["elements"]
# Azure saved both of these with an attribute it does not know.
TAKES_ANYTHING = {"base", "xsl-transform"}


def _refusal(row: dict, names: list[str]) -> str | None:
    written = "".join(f' {name}="{row["tried"][name]}"' for name in names)
    policy = row["policy"].replace("{A}", written)
    try:
        parse_policies_xml(f"<policies><{row['section']}>{policy}</{row['section']}></policies>")
    except HTTPException as exc:
        return str(exc.detail)
    return None


@pytest.mark.parametrize("row", ROWS, ids=lambda row: row["element"])
def test_each_attribute_is_declared_or_not_as_on_azure(row: dict) -> None:
    for name in row["tried"]:
        refused = f"The '{name}' attribute is not declared." in (_refusal(row, [name]) or "")
        assert refused is (name in row["undeclared"]), name


@pytest.mark.parametrize("element", [item.name for item in CATALOGUE if item.name not in TAKES_ANYTHING])
def test_every_policy_refuses_an_attribute_it_does_not_declare(element: str) -> None:
    """A new policy needs a row in `policy_attributes.py`, or a check of its own."""
    section = next(item.sections[0] for item in CATALOGUE if item.name == element)
    required = ' fragment-id="f"' if element == "include-fragment" else ""

    with pytest.raises(HTTPException) as refused:
        parse_policies_xml(f'<policies><{section}><{element}{required} zz="1" /></{section}></policies>')
    assert refused.value.detail == f"Error in element '{element}': The 'zz' attribute is not declared."


@pytest.mark.parametrize("holder", ["choose", "fragment", "return-response"])
def test_a_policy_inside_another_is_named_itself(holder: str) -> None:
    header = '<set-header name="X" exists-acton="skip"><value>a</value></set-header>'
    documents = {
        "choose": f'<choose><when condition="@(true)">{header}</when></choose>',
        "fragment": '<include-fragment fragment-id="f" />',
        "return-response": f"<return-response>{header}</return-response>",
    }
    with pytest.raises(HTTPException) as refused:
        parse_policies_xml(
            f"<policies><inbound>{documents[holder]}</inbound></policies>", policy_fragments={"f": header}
        )
    assert refused.value.detail == "Error in element 'set-header': The 'exists-acton' attribute is not declared."


def test_content_that_looks_like_a_policy_is_left_alone() -> None:
    body = '<set-body><order><trace zz="1" /><set-header zz="1" /></order></set-body>'

    assert undeclared_attribute_refusal(ElementTree.fromstring(body)) is None
