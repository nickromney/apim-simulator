"""`_routing_references` yields what the generator-per-field version it replaced yielded, in the same order.

The reference implementation below is that version, kept here as the oracle.
"""

from __future__ import annotations

import random
from collections.abc import Iterable, Iterator
from typing import Any

import pytest

import app.config_references as references
from app.config import ApiConfig, GatewayConfig, OperationConfig, RouteConfig
from app.config_references import Reference


def _each(source: str, kind: str, targets: Iterable[str | None]) -> Iterator[Reference]:
    return (Reference(source, kind, target) for target in targets if target)


def _reference_routing_references(cfg: GatewayConfig) -> Iterator[Reference]:
    for api_id, api in cfg.apis.items():
        owners: list[tuple[str, Any]] = [(f"API {api_id}", api)]
        owners.extend((f"operation {api_id}:{key}", operation) for key, operation in api.operations.items())
        for source, owner in owners:
            yield from _each(source, "backend", [owner.backend])
            yield from _each(source, "api_version_set", [owner.api_version_set])
            yield from _each(source, "product", owner.products or [])
            yield from _each(source, "tag", owner.tags)
    for route in cfg.routes:
        if route.api_id not in cfg.apis:
            source = f"route {route.name}"
            yield from _each(source, "backend", [route.backend])
            yield from _each(source, "api_version_set", [route.api_version_set])
            yield from _each(source, "product", [route.product, *route.products])


def _pick(rng: random.Random, options: list[Any]) -> Any:
    return rng.choice(options)


def _config(seed: int) -> GatewayConfig:
    rng = random.Random(seed)
    names = ["", "b1", "b2", "vs", "p1", "p2", "t1", "t2"]
    apis = {}
    for i in range(rng.randint(0, 5)):
        operations = {
            f"op{j}": OperationConfig(
                name=f"o{j}",
                url_template=f"/r{j}",
                backend=_pick(rng, [None, "", "b1", "b2"]),
                api_version_set=_pick(rng, [None, "", "vs"]),
                products=_pick(rng, [None, [], ["p1"], ["", "p2", "p1"]]),
                tags=[_pick(rng, names) for _ in range(rng.randint(0, 3))],
            )
            for j in range(rng.randint(0, 4))
        }
        apis[f"a{i}"] = ApiConfig(
            name=f"A{i}",
            path=f"p{i}",
            upstream_base_url="http://u.test",
            backend=_pick(rng, [None, "", "b1"]),
            api_version_set=_pick(rng, [None, "", "vs"]),
            products=[_pick(rng, names) for _ in range(rng.randint(0, 3))],
            tags=[_pick(rng, names) for _ in range(rng.randint(0, 3))],
            operations=operations,
        )
    cfg = GatewayConfig(apis=apis)
    cfg.routes = cfg.materialize_routes()
    for k in range(rng.randint(0, 3)):  # hand-authored routes, whose api is not in the configuration
        cfg.routes.append(
            RouteConfig(
                name=f"hand{k}",
                path_prefix=f"/h{k}",
                upstream_base_url="http://u.test",
                api_id=_pick(rng, [None, "gone"]),
                backend=_pick(rng, [None, "", "b2"]),
                product=_pick(rng, [None, "", "p1"]),
                products=[_pick(rng, names) for _ in range(rng.randint(0, 2))],
            )
        )
    return cfg


@pytest.mark.parametrize("seed", range(60))
def test_the_walk_yields_the_references_the_old_walk_did(seed: int) -> None:
    cfg = _config(seed)
    assert list(references._routing_references(cfg)) == list(_reference_routing_references(cfg))


def test_edited_in_place_to_wrong_types_it_fails_where_the_old_walk_failed() -> None:
    cfg = _config(1)
    api = next(iter(cfg.apis.values()))
    api.tags = None  # type: ignore[assignment]  # an edit from Python that the model does not stop
    outcomes = []
    for walk in (references._routing_references, _reference_routing_references):
        yielded: list[Reference] = []
        try:
            for item in walk(cfg):
                yielded.append(item)
            outcomes.append((yielded, None))
        except TypeError as exc:
            outcomes.append((yielded, str(exc)))
    assert outcomes[0] == outcomes[1]
    assert outcomes[0][1] is not None
