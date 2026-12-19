"""Levers that keep configuration load, validation and management writes from growing with size.

Each test compares an optimised path with the behaviour it replaced: a deep copy against pydantic's own,
validation against an uncached run. The failure cases matter as much as the passes.
"""

from __future__ import annotations

import copy
import random
from typing import Any

import pytest
from pydantic import BaseModel

import app.config as config_module
from app.config import ApiConfig, GatewayConfig, RouteConfig, validate_policy_config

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


def _all_models(cfg: GatewayConfig) -> list[BaseModel]:
    return [
        *cfg.routes,
        *cfg.apis.values(),
        *(operation for api in cfg.apis.values() for operation in api.operations.values()),
    ]


def _mutable_ids(value: Any) -> set[int]:
    """The id of every list, dict, set and model reachable from value."""
    found: set[int] = set()
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, (list, dict, set, BaseModel)):
            if id(item) in found:
                continue
            found.add(id(item))
        if isinstance(item, BaseModel):
            stack.extend(item.__dict__.values())
        elif isinstance(item, list):
            stack.extend(item)
        elif isinstance(item, dict):
            stack.extend(item.values())
    return found


def _children(item: Any, path: str) -> list[tuple[Any, str]]:
    if isinstance(item, BaseModel):
        return [(child, f"{path}.{name}") for name, child in item.__dict__.items()]
    if isinstance(item, list):
        return [(child, f"{path}[{index}]") for index, child in enumerate(item)]
    if isinstance(item, dict):
        return [(child, f"{path}[{key!r}]") for key, child in item.items()]
    return []


def _alias_groups(value: Any) -> set[tuple[str, ...]]:
    """Which paths hold the very same mutable object: the aliasing a deep copy has to keep."""
    paths: dict[int, list[str]] = {}
    stack = [(value, "")]
    while stack:
        item, path = stack.pop(0)
        if isinstance(item, (list, dict, set, BaseModel)):
            paths.setdefault(id(item), []).append(path)
            if len(paths[id(item)]) > 1:
                continue
        stack.extend(_children(item, path))
    return {tuple(sorted(group)) for group in paths.values() if len(group) > 1}


def _accelerated_models() -> list[type[BaseModel]]:
    found: list[type[BaseModel]] = []
    pending = list(config_module._FastDeepCopyModel.__subclasses__())
    while pending:
        kind = pending.pop()
        found.append(kind)
        pending.extend(kind.__subclasses__())
    return found


def _reference_copy(cfg: GatewayConfig, monkeypatch: pytest.MonkeyPatch) -> GatewayConfig:
    """The deep copy as pydantic makes it, with every accelerated class put back to it."""
    with monkeypatch.context() as patch:
        for kind in _accelerated_models():
            patch.setattr(kind, "__deepcopy__", BaseModel.__deepcopy__)
        return cfg.model_copy(deep=True)


def _disturb_api(api: ApiConfig, rng: random.Random) -> None:
    if rng.random() < 0.7:  # a revision carries a nested snapshot of the API, as a management write leaves it
        api.revisions = {
            "1": config_module.ApiRevisionConfig(
                revision="1", is_current=True, definition=api.model_dump(exclude={"revisions", "releases"})
            )
        }
    if rng.random() < 0.5:
        api.subscription_header_names = ["a", "b"]
    if rng.random() < 0.5:
        api.gateways = ["managed"]
    for operation in api.operations.values():
        if rng.random() < 0.5:
            operation.products = ["starter"]


def _disturb(cfg: GatewayConfig, rng: random.Random) -> None:
    """Give fields values the generator leaves at their defaults, and alias a list the way materialising does."""
    for api in cfg.apis.values():
        _disturb_api(api, rng)
    for route in cfg.routes:
        if rng.random() < 0.5:
            route.methods = ["GET", "POST"]
        if rng.random() < 0.3:
            route.products = cfg.apis[route.api_id].products  # the same list object as the API's


@pytest.mark.parametrize("seed", range(8))
def test_fast_deep_copy_equals_pydantic_deep_copy(seed: int, monkeypatch: pytest.MonkeyPatch) -> None:
    rng = random.Random(seed)
    cfg = _config(rng.randint(1, 5), rng.randint(1, 4))
    _disturb(cfg, rng)
    fast = cfg.model_copy(deep=True)
    reference = _reference_copy(cfg, monkeypatch)
    assert fast == reference == cfg
    assert fast.model_dump() == reference.model_dump()
    assert _alias_groups(fast) == _alias_groups(reference) == _alias_groups(cfg)
    assert [model.model_fields_set for model in _all_models(fast)] == [
        model.model_fields_set for model in _all_models(reference)
    ]
    assert [list(model.__dict__) for model in _all_models(fast)] == [
        list(model.__dict__) for model in _all_models(reference)
    ]


def test_every_model_in_the_configuration_module_copies_itself() -> None:
    plain = [
        kind.__name__
        for kind in vars(config_module).values()
        if isinstance(kind, type)
        and issubclass(kind, BaseModel)
        and kind.__module__ == "app.config"
        and kind.__deepcopy__ is BaseModel.__deepcopy__
    ]
    assert plain == []


def test_deep_copy_shares_no_mutable_object_with_the_source() -> None:
    cfg = _config()
    _disturb(cfg, random.Random(3))
    copied = cfg.model_copy(deep=True)
    assert not _mutable_ids(cfg) & _mutable_ids(copied)


def test_mutating_a_copy_leaves_the_source_alone() -> None:
    cfg = _config()
    snapshot = cfg.model_dump()
    copied = cfg.model_copy(deep=True)
    copied.apis["api-0"].tags.append("x")
    copied.apis["api-0"].operations["op-0"].tags.append("x")
    copied.apis["api-0"].operations["op-0"].name = "renamed"
    copied.routes[0].products.append("x")
    copied.routes[0].host_match.append("h")
    del copied.apis["api-1"]
    assert cfg.model_dump() == snapshot


def test_a_list_held_by_two_fields_stays_one_list_in_the_copy() -> None:
    cfg = _config()
    shared = ["a"]
    cfg.routes[0].products = shared
    cfg.routes[1].products = shared
    copied = cfg.model_copy(deep=True)
    assert copied.routes[0].products is copied.routes[1].products
    assert copied.routes[0].products is not shared


def test_subclass_values_are_not_taken_for_atomic() -> None:
    class Tagged(str):
        state: list[int] = []

    route = RouteConfig(name="r", path_prefix="/r", upstream_base_url="http://b.test")
    route.__dict__["name"] = Tagged("r")
    assert type(copy.deepcopy(route).__dict__["name"]) is Tagged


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


# --- Staging a write without the routes that are about to be rebuilt -----------------------------------


def _stale(cfg: GatewayConfig) -> GatewayConfig:
    """A config as a handler leaves it after deleting an API: its routes are still in the table."""
    del cfg.apis["api-1"]
    return cfg


def test_staging_copy_keeps_only_routes_that_no_api_derives() -> None:
    from app.management_service import copy_for_staging

    cfg = _config(3, 2)
    handmade = RouteConfig(name="handmade", path_prefix="/handmade", upstream_base_url="http://b.test")
    cfg.routes.append(handmade)
    _stale(cfg)  # api-1's two routes now belong to no API
    staged = copy_for_staging(cfg)
    assert [route.name for route in staged.routes] == [
        route.name for route in cfg.routes if route.api_id not in cfg.apis
    ]
    assert {route.api_id for route in staged.routes} == {"api-1", None}
    assert staged.model_dump(exclude={"routes"}) == cfg.model_dump(exclude={"routes"})
    assert all(route is not original for route in staged.routes for original in cfg.routes)


def test_staging_copy_does_not_touch_its_source() -> None:
    from app.management_service import copy_for_staging

    cfg = _config(3, 2)
    routes = cfg.routes
    before = cfg.model_dump()
    staged = copy_for_staging(cfg)
    staged.apis["api-0"].tags.append("x")
    assert cfg.routes is routes
    assert cfg.model_dump() == before


def test_staging_copy_of_a_config_without_apis_is_a_full_copy() -> None:
    from app.management_service import copy_for_staging

    cfg = GatewayConfig(
        routes=[RouteConfig(name="legacy", path_prefix="/legacy", upstream_base_url="http://b.test")],
    )
    staged = copy_for_staging(cfg)
    assert staged == cfg
    assert staged.routes[0] is not cfg.routes[0]


def _drive(monkeypatch: pytest.MonkeyPatch, *, staging: Any) -> list[Any]:
    """The same sequence of management calls, recorded as (status, body) plus the published config."""
    import httpx
    from fastapi.testclient import TestClient
    from management_auth import OPERATOR

    import app.management_service as management_service
    from app.control_plane import ControlPlaneConfig
    from app.main import create_app

    monkeypatch.setattr(management_service, "copy_for_staging", staging)
    cfg = _config(3, 2)
    cfg.control_plane = ControlPlaneConfig(enabled=True)
    cfg.routes = []
    upstream = httpx.AsyncClient(transport=httpx.MockTransport(lambda _request: httpx.Response(200)))
    base = "/apim/management"
    steps: list[tuple[str, str, dict[str, Any] | None]] = [
        ("PUT", f"{base}/apis/new", {"name": "New", "path": "new", "upstream_base_url": "http://b.test"}),
        ("PUT", f"{base}/apis/new/operations/o1", {"name": "O1", "method": "GET", "url_template": "/x/{id}"}),
        ("PUT", f"{base}/products/open", {"name": "Open", "require_subscription": False}),
        ("PUT", f"{base}/products/open/apis/new", {}),
        ("PUT", f"{base}/products/open/apis/api-0", {}),
        ("PUT", f"{base}/policies/api/new", {"xml": POLICY.format(n="new")}),
        ("PUT", f"{base}/policies/api/new", {"xml": BROKEN}),
        ("PUT", f"{base}/apis/api-1", {"name": "API 1", "path": "svc0", "upstream_base_url": "http://b.test"}),
        ("DELETE", f"{base}/products/open", None),
        ("DELETE", f"{base}/apis/api-1", None),
        ("PUT", f"{base}/apis/api-1/operations/o1", {"name": "O1", "url_template": "/x"}),
        ("POST", f"{base}/reset", None),
    ]
    recorded: list[Any] = []
    with TestClient(create_app(config=cfg, http_client=upstream)) as client:
        for method, url, body in steps:
            response = client.request(method, url, json=body, headers=OPERATOR)
            recorded.append((method, url, response.status_code, response.json()))
        published = client.app.state.gateway_config  # ty: ignore[unresolved-attribute] -- set by the lifespan
        recorded.append(published.model_dump())
        recorded.append([route.model_dump() for route in published.routes])
    return recorded


def test_management_writes_answer_and_publish_as_they_did_with_a_full_copy(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.management_service import copy_for_staging

    new = _drive(monkeypatch, staging=copy_for_staging)
    old = _drive(monkeypatch, staging=lambda cfg: cfg.model_copy(deep=True))
    statuses = [entry[2] for entry in new[:-2]]
    assert 400 in statuses and statuses.count(200) >= 8  # the broken policy is refused, the rest are saved
    assert new == old


def test_a_text_edited_away_is_not_kept_by_either_policy_cache() -> None:
    import app.config_references as references

    references._ELEMENT_REFERENCES.clear()
    cfg = _config(3, 2)
    for n in range(40):  # forty edits of one document, as a script driving the management API makes
        cfg.apis["api-0"].policies_xml = POLICY.format(n=1000 + n)
        cfg.routes = cfg.materialize_routes()
        assert _validation_outcome(cfg) is None
    held = {xml for _, xml in config_module._policy_xml_entries(cfg)}
    assert config_module._SYNTAX_VALID == held
    assert {text for text, _ in references._ELEMENT_REFERENCES} <= held | set(cfg.policy_fragments.values())
    assert POLICY.format(n=1000) not in config_module._SYNTAX_VALID
