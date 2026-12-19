"""`MultiValueMap.copy` builds the clone from its dicts; it must equal one built name by name, and share nothing."""

from __future__ import annotations

import random

import pytest

from app.policy_model import MultiValueMap

NAMES = ["Accept", "accept", "ACCEPT", "X-Id", "x-id", "Set-Cookie", "", "İ", "i̇", "ß", "SS", "Q"]
VALUES = ["a", "", 1, None, ["a", "b"], ("c",), [], [1, None]]


def _reference_copy(target: MultiValueMap) -> MultiValueMap:
    return MultiValueMap(target.as_dict_lists())


def _state(target: MultiValueMap) -> tuple:
    return (
        list(target),
        [(name, stored, list(values)) for name, (stored, values) in target._values.items()],
        target._stored,
        target.as_header_pairs(),
        [(name, name in target, target.get(name), target.get_list(name)) for name in NAMES],
    )


@pytest.mark.parametrize("seed", range(30))
def test_copy_matches_a_copy_built_name_by_name(seed: int) -> None:
    rng = random.Random(seed)
    target = MultiValueMap()
    for _ in range(rng.randrange(12)):
        name = rng.choice(NAMES)
        if rng.random() < 0.2 and name in target:
            del target[name]
        else:
            target[name] = rng.choice(VALUES)
    clone, reference = target.copy(), _reference_copy(target)
    assert type(clone) is MultiValueMap
    assert _state(clone) == _state(reference)


def test_a_copy_shares_no_state_with_its_source() -> None:
    source = MultiValueMap({"X-Id": ["1", "2"], "Accept": "a"})
    clone = source.copy()
    clone._values["X-Id"][1].append("3")
    clone["accept"] = "b"
    clone["New"] = "n"
    del clone["x-id"]
    assert source.as_dict_lists() == {"X-Id": ["1", "2"], "Accept": ["a"]}
    assert source._stored == {"x-id": "X-Id", "accept": "Accept"}
    source["x-id"] = "9"
    assert "x-id" not in clone and clone.as_dict_lists() == {"Accept": ["b"], "New": ["n"]}
