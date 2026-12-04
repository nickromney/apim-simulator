"""MultiValueMap finds a name through an index; it must behave as the scan did.

`_ScanningMap` is the lookup as it was before the index: a case-folded scan of
the stored names. Seeded random operation sequences run against both, and
every observable result has to agree after every step.
"""

from __future__ import annotations

import random
from typing import Any

import pytest

from app.policy import MultiValueMap

NAMES = ["Accept", "accept", "ACCEPT", "X-Id", "x-id", "Set-Cookie", "set-cookie", "", "İ", "i̇", "ß", "SS", "Q"]
VALUES: list[Any] = ["a", "", 1, None, ["a", "b"], ("c",), [], [1, None]]


class _ScanningMap(MultiValueMap):
    def _stored_key(self, key: str) -> str | None:
        lowered = str(key).lower()
        return next((stored for stored in self._values if stored.lower() == lowered), None)


def _outcome(action) -> Any:
    try:
        return ("ok", action())
    except KeyError as exc:
        return ("KeyError", exc.args)


def _observe(target: MultiValueMap) -> tuple:
    return (
        list(target),
        len(target),
        target.as_dict_lists(),
        target.as_pairs(),
        target.as_header_pairs(),
        [(name, name in target, target.get(name), target.get_list(name, ["default"])) for name in NAMES],
        target.copy().as_pairs(),
    )


def _step(rng: random.Random):
    name, value = rng.choice(NAMES), rng.choice(VALUES)
    clear = rng.random() < 0.1
    return rng.choice(
        [
            lambda m: m.__setitem__(name, value),
            lambda m: m.__setitem__(name, value),
            lambda m: m.set_list(name, [str(value)]),
            lambda m: m.__delitem__(name),
            lambda m: m.__getitem__(name),
            lambda m: m.pop(name),
            lambda m: m.pop(name, "missing"),
            lambda m: m.setdefault(name, value),
            lambda m: m.update({name: value, name.upper(): "u"}),
            lambda m: m.popitem(),
            lambda m: m.clear() if clear else None,
        ]
    )


@pytest.mark.parametrize("seed", range(40))
def test_indexed_lookup_matches_the_scan(seed: int) -> None:
    rng = random.Random(seed)
    initial = {rng.choice(NAMES): rng.choice(VALUES) for _ in range(rng.randrange(5))}
    indexed, scanning = MultiValueMap(initial), _ScanningMap(initial)
    assert _observe(indexed) == _observe(scanning)
    for _ in range(200):
        step = _step(rng)
        assert _outcome(lambda: step(indexed)) == _outcome(lambda: step(scanning))  # noqa: B023 - called at once
        assert _observe(indexed) == _observe(scanning)
        assert indexed._stored == {stored.lower(): stored for stored in indexed._values}
