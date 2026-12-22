"""policy_references keeps what a text says per text; what that names still follows the configuration.

The reference below is the function as it was before the per-text cache: parse, walk, resolve, every call.
"""

from __future__ import annotations

import random

import pytest
from defusedxml import ElementTree

import app.config_references as references
from app.config import GatewayConfig
from app.config_references import _find_named_value, _literal_id
from app.named_values import named_value_references, resolve_named_values_in_text
from app.policy_catalogue import backend_attribute
from app.policy_rawxml import parse_policy_xml


def _reference(xml: str, cfg: GatewayConfig, *, fragment: bool = False) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for name in named_value_references(xml):
        found.append(("named_value", _find_named_value(cfg, name)[0]))
    try:
        root = parse_policy_xml(f"<fragment>{xml}</fragment>" if fragment else xml)
    except ElementTree.ParseError:
        return found
    for element in root.iter():
        found += _element_references(element, cfg)
    return found


def _element_references(element: ElementTree.Element, cfg: GatewayConfig) -> list[tuple[str, str]]:
    if element.tag == "include-fragment":
        return [("policy_fragment", resolve_named_values_in_text(element.get("fragment-id", ""), cfg))]
    found: list[tuple[str, str]] = []
    schema_id = _literal_id(element.attrib.get("schema-id", ""), cfg)
    if schema_id:
        found.append(("global_schema", schema_id))
    attribute = backend_attribute(element.tag)
    backend_id = None if attribute is None else _literal_id(element.attrib.get(attribute, ""), cfg)
    if backend_id:
        found.append(("backend", backend_id))
    return found


PIECES = [
    '<include-fragment fragment-id="frag-a" />',
    '<include-fragment fragment-id="{{frag-name}}" />',
    '<include-fragment fragment-id="" />',
    '<set-backend-service backend-id="be-1" />',
    '<set-backend-service backend-id="{{be-name}}" />',
    '<set-backend-service backend-id="@(context.Variables[&quot;b&quot;])" />',
    '<set-backend-service backend-id="" />',
    '<validate-content unspecified-content-type-action="ignore" schema-id="schema-1" />',
    '<set-header name="x" exists-action="override"><value>{{plain}}</value></set-header>',
    "<base />",
    "<unclosed>",
]


def _config() -> GatewayConfig:
    return GatewayConfig.model_validate(
        {
            "named_values": {
                "frag-name": {"value": "frag-b"},
                "be-name": {"value": "be-2"},
                "plain": {"value": "p"},
            }
        }
    )


def _document(rng: random.Random) -> str:
    body = "".join(rng.choice(PIECES) for _ in range(rng.randint(0, 5)))
    return f"<policies><inbound>{body}</inbound></policies>"


@pytest.fixture(autouse=True)
def _fresh_cache() -> None:
    references._ELEMENT_REFERENCES.clear()


@pytest.mark.parametrize("seed", range(10))
def test_cached_references_equal_the_uncached_reference(seed: int) -> None:
    rng = random.Random(seed)
    cfg = _config()
    texts = [_document(rng) for _ in range(40)]
    for _ in range(3):  # the second and third passes are served from the cache
        for text in texts:
            for fragment in (False, True):
                assert references.policy_references(text, cfg, fragment=fragment) == _reference(
                    text, cfg, fragment=fragment
                )


def test_named_values_are_resolved_against_the_configuration_at_each_call() -> None:
    text = '<policies><inbound><set-backend-service backend-id="{{be-name}}" /></inbound></policies>'
    cfg = _config()
    assert references.policy_references(text, cfg) == [("named_value", "be-name"), ("backend", "be-2")]
    cfg.named_values["be-name"].value = "be-3"
    assert references.policy_references(text, cfg) == [("named_value", "be-name"), ("backend", "be-3")]
    del cfg.named_values["be-name"]
    assert references.policy_references(text, cfg) == _reference(text, cfg)


def test_a_fragment_include_naming_a_named_value_follows_its_value() -> None:
    text = '<policies><inbound><include-fragment fragment-id="{{frag-name}}" /></inbound></policies>'
    cfg = _config()
    assert ("policy_fragment", "frag-b") in references.policy_references(text, cfg)
    cfg.named_values["frag-name"].value = "frag-c"
    assert ("policy_fragment", "frag-c") in references.policy_references(text, cfg)


def test_the_fragment_flag_is_part_of_the_key() -> None:
    text = (
        '<include-fragment fragment-id="f" /><include-fragment fragment-id="g" />'  # two roots: only a fragment parses
    )
    cfg = _config()
    assert references.policy_references(text, cfg, fragment=True) == _reference(text, cfg, fragment=True)
    assert references.policy_references(text, cfg) == _reference(text, cfg)
    assert references.policy_references(text, cfg) != references.policy_references(text, cfg, fragment=True)


def test_the_cache_is_emptied_at_its_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(references, "_ELEMENT_REFERENCES_CAP", 4)
    cfg = _config()
    for index in range(20):
        text = f'<policies><inbound><include-fragment fragment-id="f{index}" /></inbound></policies>'
        assert references.policy_references(text, cfg) == _reference(text, cfg)
    assert len(references._ELEMENT_REFERENCES) <= 4
    first = '<policies><inbound><include-fragment fragment-id="f0" /></inbound></policies>'
    assert references.policy_references(first, cfg) == _reference(first, cfg)


def test_a_text_that_does_not_parse_still_reports_its_named_values_only() -> None:
    text = "<policies><inbound>{{plain}}"
    cfg = _config()
    assert references.policy_references(text, cfg) == [("named_value", "plain")] == _reference(text, cfg)
    assert references.policy_references(text, cfg) == [("named_value", "plain")]


def test_validate_references_reports_what_it_reported_before_after_a_cached_walk() -> None:
    cfg = GatewayConfig.model_validate(
        {
            "apis": {
                "a": {
                    "name": "A",
                    "path": "a",
                    "upstream_base_url": "http://b.test",
                    "policies_xml": '<policies><inbound><include-fragment fragment-id="missing" /></inbound></policies>',
                    "operations": {"o": {"name": "O", "url_template": "/o"}},
                }
            }
        }
    )
    for _ in range(2):
        with pytest.raises(ValueError, match="Unknown policy fragment referenced: missing"):
            references.validate_references(cfg)
