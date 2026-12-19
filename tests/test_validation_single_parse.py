"""One parse of a policy document serves both the syntax check and the reference scan.

`validate_policy_config` checked each document's syntax and then, in `validate_references`, parsed the
same text again to find what it names. The syntax check now hands the tree it parsed to the reference
cache. What is reported, and which error wins when a document is both malformed and names something
missing, is unchanged: the syntax check still runs first and raises first.
"""

from __future__ import annotations

import random

import pytest

import app.config as config_module
import app.config_references as references
import app.effective_policy as effective_policy
from app.config import GatewayConfig, validate_policy_config
from app.policy_rawxml import parse_policy_xml


def _doc(body: str) -> str:
    return f"<policies><inbound>{body}</inbound><backend><base /></backend></policies>"


def _config(documents: dict[str, str]) -> GatewayConfig:
    cfg = GatewayConfig.model_validate(
        {
            "named_values": {"nv": {"value": "b1"}},
            "backends": {"b1": {"url": "http://b.test"}},
            "apis": {
                api_id: {
                    "name": api_id,
                    "path": api_id,
                    "upstream_base_url": "http://u.test",
                    "policies_xml": xml,
                    "operations": {"o": {"name": "o", "url_template": "/o"}},
                }
                for api_id, xml in documents.items()
            },
        }
    )
    cfg.routes = cfg.materialize_routes()
    return cfg


@pytest.fixture(autouse=True)
def _fresh_caches() -> None:
    config_module._SYNTAX_VALID.clear()
    references._ELEMENT_REFERENCES.clear()


@pytest.fixture
def parsed(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []
    for module in (effective_policy, references):
        original = module.parse_policy_xml

        def counting(xml: str, *, keep_comments: bool = False, _original=original) -> object:
            seen.append(xml)
            return _original(xml, keep_comments=keep_comments)

        monkeypatch.setattr(module, "parse_policy_xml", counting)
    return seen


def test_a_distinct_document_is_parsed_once_for_syntax_and_references(parsed: list[str]) -> None:
    documents = {f"a{i}": _doc(f'<set-backend-service backend-id="b1" /><base /><!-- {i} -->') for i in range(6)}
    cfg = _config(documents)
    validate_policy_config(cfg)
    assert sorted(parsed) == sorted(documents.values())  # the policy texts, once each, no fragment parse


def test_a_second_validation_parses_nothing(parsed: list[str]) -> None:
    cfg = _config({"a": _doc("<base />"), "b": _doc('<set-backend-service backend-id="{{nv}}" />')})
    validate_policy_config(cfg)
    first = len(parsed)
    validate_policy_config(cfg)
    assert len(parsed) == first


def test_the_findings_are_what_a_separate_scan_finds() -> None:
    xml = _doc(
        '<include-fragment fragment-id="f1" /><set-backend-service backend-id="b1" />'
        '<validate-content unspecified-content-type-action="ignore" max-size="1" size-exceeded-action="ignore">'
        '<content type="application/json" validate-as="json" action="prevent" schema-id="s1" /></validate-content>'
    )
    expected = references._scan_elements(parse_policy_xml(xml))
    cfg = _config({"a": xml})
    cfg.policy_fragments["f1"] = "<base2 />"
    cfg.global_schemas = {}
    config_module._check_policy_syntax(xml)
    assert references._ELEMENT_REFERENCES[(xml, False)] == expected
    assert expected == (("fragment", "f1"), ("backend", "b1"), ("schema", "s1"))


@pytest.mark.parametrize(
    ("xml", "message"),
    [
        ("<policies><inbound>", "Invalid policies XML"),
        ("<fragment><base /></fragment>", "Policies XML must have <policies> root"),
    ],
)
def test_a_text_that_fails_the_syntax_check_is_not_noted_and_its_error_wins(xml: str, message: str) -> None:
    # The document also names a backend that is not configured; the syntax error is reported first.
    broken = xml + '<set-backend-service backend-id="ghost" />' if xml.startswith("<policies") else xml
    cfg = _config({"a": broken})
    with pytest.raises(ValueError, match=message) as caught:
        validate_policy_config(cfg)
    assert "Invalid policy XML at API a" in str(caught.value)
    assert (broken, False) not in references._ELEMENT_REFERENCES
    assert broken not in config_module._SYNTAX_VALID


def test_a_missing_backend_in_a_well_formed_document_is_still_reported() -> None:
    cfg = _config({"a": _doc('<set-backend-service backend-id="ghost" />')})
    with pytest.raises(ValueError, match="unknown backend referenced by policy: ghost"):
        validate_policy_config(cfg)


def test_the_noted_findings_follow_the_cap_and_the_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(references, "_ELEMENT_REFERENCES_CAP", 3)
    for index in range(10):
        config_module._check_policy_syntax(_doc(f'<set-backend-service backend-id="b{index}" />'))
    assert len(references._ELEMENT_REFERENCES) <= 3
    monkeypatch.undo()
    cfg = _config({"a": _doc("<base />")})
    validate_policy_config(cfg)
    # After a configuration passes, only its own texts are kept by both caches.
    assert {key[0] for key in references._ELEMENT_REFERENCES} <= {_doc("<base />")}
    assert config_module._SYNTAX_VALID == {_doc("<base />")}


@pytest.mark.parametrize("seed", range(8))
def test_validation_then_references_equal_an_uncached_reference_run(seed: int) -> None:
    rng = random.Random(seed)
    pieces = [
        '<set-backend-service backend-id="b1" />',
        '<set-backend-service backend-id="ghost" />',
        '<include-fragment fragment-id="{{nv}}" />',
        "<base />",
        "<unclosed>",
    ]
    for _ in range(12):
        documents = {
            f"a{i}": rng.choice([_doc("".join(rng.choice(pieces) for _ in range(3))), "<fragment />", "<policies"])
            for i in range(rng.randint(1, 4))
        }
        cfg = _config(documents)
        try:
            validate_policy_config(cfg)
            outcome = "ok"
        except ValueError as exc:
            outcome = str(exc)
        after_warm = list(references.references(cfg))

        config_module._SYNTAX_VALID.clear()
        references._ELEMENT_REFERENCES.clear()
        try:
            validate_policy_config(cfg)
            cold_outcome = "ok"
        except ValueError as exc:
            cold_outcome = str(exc)
        assert cold_outcome == outcome
        assert references.references(cfg) == after_warm
