"""context.Request.Headers splits a caller's values as before; the reference is a frozen copy of the old helper."""

from __future__ import annotations

import random
from typing import Any

import pytest

from app.apim_expr import _CONNECTION_OPTIONS, _UNSPLIT_HEADERS, _header_values
from app.apim_expr_dotnet import DOTNET_WHITESPACE


def _reference(name: str, values: list[Any], *, set_by_policy: bool = False) -> list[str]:
    if name.lower() == "connection":
        parts = [part.strip() for value in values for part in str(value).split(",")]
        options = [part for part in parts if part.lower() in _CONNECTION_OPTIONS]
        return options or parts
    if set_by_policy or name.lower() in _UNSPLIT_HEADERS:
        return list(values)
    return [
        part.strip(DOTNET_WHITESPACE) if "," in str(value) else part
        for value in values
        for part in str(value).split(",")
    ]


_NAMES = ["Accept", "x-multi", "Connection", "connection", "Authorization", "COOKIE", "User-Agent", "x-Tenant"]
_PIECES = ["a", "b", " ", ",", ", ", "\u00a0", "\u2003", "\t", "\x1c", "close", "keep-alive", "x-hop", '"q,r"', ""]


def _value(rng: random.Random) -> Any:
    if rng.random() < 0.1:
        return rng.randint(-5, 5)
    return "".join(rng.choice(_PIECES) for _ in range(rng.randint(0, 6)))


@pytest.mark.parametrize("seed", range(40))
def test_split_matches_the_frozen_helper(seed: int) -> None:
    rng = random.Random(seed)
    for _ in range(50):
        name = rng.choice(_NAMES)
        values = [_value(rng) for _ in range(rng.randint(0, 4))]
        policy = rng.random() < 0.2
        result = _header_values(name, values, set_by_policy=policy)
        assert result == _reference(name, values, set_by_policy=policy)
        assert result is not values
