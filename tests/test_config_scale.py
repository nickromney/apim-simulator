"""Levers that keep configuration load, validation and management writes from growing with size.

Each test compares an optimised path with the behaviour it replaced: a deep copy against pydantic's own,
validation against an uncached run. The failure cases matter as much as the passes.
"""

from __future__ import annotations

import random
from typing import Any

import pytest

import app.config as config_module
from app.config import GatewayConfig, validate_policy_config

POLICY = (
    "<policies><inbound><base /><set-header name='x-api' exists-action='override'><value>{n}</value></set-header>"
    "</inbound><backend><base /></backend><outbound><base /></outbound><on-error><base /></on-error></policies>"
)
BROKEN = "<policies><inbound><base /></policies>"
WRONG_ROOT = "<policy><inbound /></policy>"


def _config(apis: int = 4, operations: int = 3, *, shared_policy: bool = False) -> GatewayConfig:
    cfg = GatewayConfig.model_validate(
        {
            "allow_anonymous": True,
            "apis": {
                f"api-{i}": {
                    "name": f"API {i}",
                    "path": f"svc{i}",
                    "upstream_base_url": "http://backend.test",
                    "subscription_required": False,
                    "products": ["starter"],
                    "tags": ["t"],
                    "policies_xml": POLICY.format(n=0 if shared_policy else i),
                    "operations": {
                        f"op-{j}": {
                            "name": f"Operation {j}",
                            "method": "GET",
                            "url_template": f"/r{j}/{{id}}",
                            "policies_xml": POLICY.format(n=f"{i}.{j}") if j == 0 else None,
                            "tags": ["t"],
                        }
                        for j in range(operations)
                    },
                }
                for i in range(apis)
            },
            "products": {"starter": {"name": "Starter", "require_subscription": False}},
            "tags": {"t": {"display_name": "T"}},
        }
    )
    cfg.routes = cfg.materialize_routes()
    return cfg


# --- Policy syntax validation -------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _fresh_syntax_cache() -> Any:
    config_module._SYNTAX_VALID.clear()
    yield
    config_module._SYNTAX_VALID.clear()


def _validation_outcome(cfg: GatewayConfig) -> str | None:
    try:
        validate_policy_config(cfg)
    except ValueError as exc:
        return str(exc)
    return None


def _uncached_outcome(cfg: GatewayConfig, monkeypatch: pytest.MonkeyPatch) -> str | None:
    with monkeypatch.context() as patch:
        from app.effective_policy import validate_policy_xml_syntax

        patch.setattr(config_module, "_check_policy_syntax", validate_policy_xml_syntax)
        return _validation_outcome(cfg)


@pytest.mark.parametrize("seed", range(12))
def test_cached_validation_reports_what_uncached_validation_reports(seed: int, monkeypatch: pytest.MonkeyPatch) -> None:
    rng = random.Random(seed)
    cfg = _config(rng.randint(2, 5), rng.randint(1, 3), shared_policy=rng.random() < 0.5)
    for _ in range(6):
        api_id = rng.choice(list(cfg.apis))
        api = cfg.apis[api_id]
        target: Any = api if rng.random() < 0.5 else rng.choice(list(api.operations.values()))
        target.policies_xml = rng.choice([POLICY.format(n=rng.randint(0, 3)), BROKEN, WRONG_ROOT, None, ""])
        cfg.routes = cfg.materialize_routes()
        expected = _uncached_outcome(cfg, monkeypatch)
        # twice with a warm cache: a text that passed must not hide one that did not
        assert _validation_outcome(cfg) == expected
        assert _validation_outcome(cfg) == expected


def test_a_text_edited_from_valid_to_broken_is_refused_with_its_own_location() -> None:
    cfg = _config(2, 2)
    assert _validation_outcome(cfg) is None
    cfg.apis["api-1"].operations["op-0"].policies_xml = BROKEN
    cfg.routes = cfg.materialize_routes()
    message = _validation_outcome(cfg)
    assert message is not None
    assert "operation api-1:op-0" in message


def test_a_broken_text_is_never_remembered_as_valid() -> None:
    cfg = _config(1, 1)
    cfg.apis["api-0"].policies_xml = BROKEN
    cfg.routes = cfg.materialize_routes()
    first = _validation_outcome(cfg)
    assert first is not None
    assert BROKEN not in config_module._SYNTAX_VALID
    assert _validation_outcome(cfg) == first


def test_each_distinct_text_is_parsed_once_however_many_routes_repeat_it(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.effective_policy as effective_policy

    cfg = _config(5, 4, shared_policy=True)  # 20 routes, every one carrying the API's text
    calls: list[str] = []
    original = effective_policy.validate_policy_xml_syntax

    def counting(xml: str) -> None:
        calls.append(xml)
        original(xml)

    monkeypatch.setattr(effective_policy, "validate_policy_xml_syntax", counting)
    validate_policy_config(cfg)
    assert len(calls) == len(set(calls))
    first = len(calls)
    validate_policy_config(cfg)
    assert len(calls) == first  # a second pass over the same texts parses nothing


def test_the_cache_is_emptied_at_its_cap_and_an_evicted_text_is_checked_again(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config_module, "_SYNTAX_VALID_CAP", 3)
    cfg = _config(6, 2)
    assert _validation_outcome(cfg) is None
    assert len(config_module._SYNTAX_VALID) <= 3
    cfg.apis["api-0"].policies_xml = BROKEN  # api-0's text was evicted long ago
    cfg.routes = cfg.materialize_routes()
    assert _validation_outcome(cfg) == _uncached_outcome(cfg, monkeypatch)
    assert "api-0" in (_validation_outcome(cfg) or "")
