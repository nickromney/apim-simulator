"""The keyed walk (`keys=True`) redacts dict keys as it does values, and nothing else changes.

Keys are opt-in: a projection's keys are model field names that a PUT writes back, so the default walk
leaves them alone (`test_secret_masking_walk.py`). The keyed walk is for answers whose keys are data.
"""

from __future__ import annotations

import random
import re
from typing import Any

import pytest
from fastapi.testclient import TestClient
from management_auth import OPERATOR
from recursion_depth import deepest, skip_under_mutmut, with_headroom

import app.named_values as named_values
from app.config import GatewayConfig
from app.main import create_app
from app.management_body import SECRET_MASK


def _cfg(*values: str) -> GatewayConfig:
    return GatewayConfig.model_validate(
        {"named_values": {f"s{i}": {"value": value, "secret": True} for i, value in enumerate(values)}}
    )


def _redact(text: str, secrets: tuple[str, ...]) -> str:
    for secret in secrets:
        text = re.sub(re.escape(secret), SECRET_MASK, text, flags=re.IGNORECASE)
    return text


def _reference(value: Any, secrets: tuple[str, ...]) -> Any:
    """Every key redacted one secret at a time, whatever the dict, as the walk does with a value."""

    def walk(item: Any) -> Any:
        if isinstance(item, str):
            return _redact(item, secrets)
        if isinstance(item, bytes):
            return _redact(item.decode("utf-8", "replace"), secrets)
        if isinstance(item, dict):
            return {_redact(str(key), secrets): walk(child) for key, child in item.items()}
        if isinstance(item, list):
            return [walk(child) for child in item]
        return item

    return walk(value)


class LoudStr(str):
    pass


class Odd(str):
    def __str__(self) -> str:
        return "ab" + "zz"


class Disagreeing(dict):
    """A dict subclass whose iteration is not its keys."""

    def __iter__(self):
        return iter(["clean"] * len(self))


def test_the_default_walk_leaves_keys_and_the_keyed_walk_masks_them() -> None:
    cfg = _cfg("S1", "S2")
    payload = {"a-S1": "b-S1", 7: {"S2": 1}}
    assert named_values.mask_secret_data(payload, cfg) == {"a-S1": "b-***", "7": {"S2": 1}}
    assert named_values.mask_secret_data(payload, cfg, keys=True) == {"a-***": "b-***", "7": {"***": 1}}
    assert named_values.mask_each([payload], cfg, keys=True) == [{"a-***": "b-***", "7": {"***": 1}}]
    assert named_values.mask_each([payload], cfg) == [{"a-S1": "b-***", "7": {"S2": 1}}]


def test_keys_that_are_one_once_masked_share_the_place_of_the_first_and_the_value_of_the_last() -> None:
    cfg = _cfg("S1", "S2")
    masked = named_values.mask_secret_data({"first": 1, "x-S1": 2, "mid": 3, "x-S2": 4, "x-***": 5}, cfg, keys=True)
    assert masked == {"first": 1, "x-***": 5, "mid": 3}
    assert list(masked) == ["first", "x-***", "mid"]


@pytest.mark.parametrize("size", [3, 24, 25, 300])
@pytest.mark.parametrize("where", ["none", "first", "last", "non-str", "subclass-str"])
def test_a_secret_in_a_key_is_found_in_a_small_dict_and_a_big_one(size: int, where: str) -> None:
    cfg = _cfg("S1", "S2")
    keys: list[Any] = [f"key-{i}" for i in range(size)]
    if where == "first":
        keys[0] = "head-S1"
    elif where == "last":
        keys[-1] = "S2-tail"
    elif where == "non-str":
        keys[-1] = 12345
    elif where == "subclass-str":
        keys[-1] = LoudStr("loud-S1")
    payload = {key: i for i, key in enumerate(keys)}
    for _ in range(2):  # the second walk answers from what the first remembered
        assert named_values.mask_secret_data(payload, cfg, keys=True) == _reference(payload, ("S1", "S2"))
    assert not any("S1" in key or "S2" in key for key in named_values.mask_secret_data(payload, cfg, keys=True))


@pytest.mark.parametrize("size", [3, 30, 300])
def test_a_dict_subclass_that_iterates_something_else_is_still_masked_by_its_keys(size: int) -> None:
    payload = Disagreeing({f"k{i}-SECRET": i for i in range(size)})
    masked = named_values.mask_secret_data(payload, _cfg("SECRET"), keys=True)
    assert list(masked) == [f"k{i}-***" for i in range(size)]


def test_what_one_walk_remembers_about_keys_is_not_used_for_other_secrets() -> None:
    payload = {"a-S1": 1, "b-S2": 2}
    assert named_values.mask_secret_data(payload, _cfg("S1"), keys=True) == {"a-***": 1, "b-S2": 2}
    assert named_values.mask_secret_data(payload, _cfg("S2"), keys=True) == {"a-S1": 1, "b-***": 2}
    assert named_values.mask_secret_data(payload, _cfg(), keys=True) == payload


def _random_text(rng: random.Random, n: int = 4) -> str:
    return "".join(rng.choice("ab\n*c") for _ in range(rng.randint(0, n)))


def _random_key(rng: random.Random) -> Any:
    pick = rng.random()
    if pick < 0.7:
        return _random_text(rng)
    if pick < 0.8:
        return rng.randint(0, 3)
    if pick < 0.9:
        return _random_text(rng).encode()
    return Odd(_random_text(rng))


def _random_value(rng: random.Random, depth: int = 0) -> Any:
    if depth > 2 or rng.random() < 0.4:
        return _random_text(rng)
    if rng.random() < 0.5:
        return [_random_value(rng, depth + 1) for _ in range(rng.randint(0, 3))]
    size = rng.choice([0, 3, 24, 25, 26, 40])
    kind = rng.choice([dict, dict, dict, Disagreeing])
    return kind({_random_key(rng): _random_value(rng, depth + 1) for _ in range(size)})


def test_the_keyed_walk_equals_redacting_each_key_one_secret_at_a_time() -> None:
    rng = random.Random(1)
    compared = 0
    for _ in range(2000):
        secrets = tuple(
            {s for s in ("".join(rng.choice("ab\n*c") for _ in range(rng.randint(1, 3))) for _ in range(3)) if s}
        )[: rng.randint(1, 3)]
        value = _random_value(rng)
        got = named_values._keyed_copy(value, secrets)
        assert got == _reference(value, secrets)
        if isinstance(got, dict):
            assert list(got) == list(_reference(value, secrets))
        compared += 1
    assert compared == 2000


@pytest.mark.parametrize("container", ["dict", "list", "mixed"])
def test_the_keyed_walk_goes_as_deep_as_the_default_walk(container: str) -> None:
    def nest(depth: int) -> Any:
        value: Any = "the S3CRET leaf"
        for level in range(depth):
            kind = container if container != "mixed" else ("dict", "list")[level % 2]
            value = [value] if kind == "list" else {"k-S3CRET": value}
        return value

    skip_under_mutmut()

    def reach(copy: Any) -> int:
        return with_headroom(lambda: deepest(lambda depth: copy(nest(depth), ("S3CRET",))))

    keyed, default = reach(named_values._keyed_copy), reach(named_values._masked_copy)
    assert keyed >= 400, keyed  # deep enough that a second frame for each level would overflow
    # Measured to the level, the leaves may differ by a few frames; a second frame a level costs hundreds.
    assert keyed >= default - 8, (keyed, default)


def test_a_model_field_name_that_holds_a_secret_is_not_renamed_by_a_projection() -> None:
    """The console GETs an API, edits it and PUTs it back: a field called `api_version_set` must stay."""
    config = GatewayConfig.model_validate(
        {
            "allow_anonymous": True,
            "control_plane": {"enabled": True},
            "named_values": {"a": {"value": "true", "secret": True}, "b": {"value": "api", "secret": True}},
            "apis": {"chat": {"name": "chat", "path": "chat", "upstream_base_url": "http://u.test"}},
        }
    )
    with TestClient(create_app(config=config)) as client:
        read = client.get("/apim/management/apis/chat", headers=OPERATOR)
        written = client.put("/apim/management/apis/chat", headers=OPERATOR, json=read.json())
        assert read.status_code == 200 and "***_version_set" not in read.text
        assert written.status_code == 200, written.text


@pytest.mark.parametrize("seen", ["TopSecret-9", "topsecret-9", "TOPSECRET-9", "tOPsECRET-9"])
def test_a_secret_is_masked_in_any_letter_case(seen: str) -> None:
    """A host name is lower-cased before it is recorded, so a secret can come back in another case."""
    cfg = _cfg("TopSecret-9")
    payload = {"host": f"{seen}.example.test", f"by-{seen}": [f"a {seen} b", {"deep": seen}], "plain": "topsecret"}
    assert named_values.mask_secret_data(payload, cfg) == {
        "host": "***.example.test",
        f"by-{seen}": ["a *** b", {"deep": "***"}],
        "plain": "topsecret",
    }
    assert named_values.mask_secret_data(payload, cfg, keys=True) == {
        "host": "***.example.test",
        "by-***": ["a *** b", {"deep": "***"}],
        "plain": "topsecret",
    }
    assert named_values.mask_secret_text(f"x {seen} y", cfg) == "x *** y"
