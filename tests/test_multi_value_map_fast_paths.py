"""`MultiValueMap` lookups skip `str()` for an exact str, and `clear` drops everything at once.

The oracle is a frozen copy of the class before that change (`_OldMap`, without
the generation counter it did not have), driven through the same random
operations, including keys that are not exact strings.
"""

from __future__ import annotations

import random
from collections.abc import Iterator, MutableMapping
from typing import Any

import pytest

from app.policy_model import MultiValueMap


class _OldMap(MutableMapping[str, str]):
    def __init__(self, values: Any = None):
        self._values: dict[str, tuple[str, list[str]]] = {}
        self._stored: dict[str, str] = {}
        for key, value in (values or {}).items():
            self[key] = value

    def _stored_key(self, key: str) -> str | None:
        return self._stored.get(str(key).lower())

    def __getitem__(self, key: str) -> str:
        stored = self._stored_key(key)
        if stored is None:
            raise KeyError(key)
        return ",".join(self._values[stored][1])

    def __setitem__(self, key: str, value: Any) -> None:
        name = str(key)
        stored = self._stored_key(name) or name
        values = value if isinstance(value, (list, tuple)) else [value]
        self._values[stored] = (stored, [str(item) for item in values])
        self._stored[stored.lower()] = stored

    def __delitem__(self, key: str) -> None:
        stored = self._stored_key(key)
        if stored is None:
            raise KeyError(key)
        del self._values[stored]
        del self._stored[stored.lower()]

    def __iter__(self) -> Iterator[str]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def get_list(self, key: str, default: list[str] | None = None) -> list[str] | None:
        stored = self._stored_key(key)
        if stored is None:
            return default
        return list(self._values[stored][1])


class _Text(str):
    def lower(self) -> str:  # str() of a subclass gives a plain str, so this is never what files a name
        return "subclass-lower"


class _Unprintable:
    def __str__(self) -> str:
        raise ValueError("no text")


KEYS: list[Any] = ["Accept", "accept", "ACCEPT", "X-Id", "", "İ", "i̇", "ß", "SS", 7, None, "None", _Text("Accept")]
VALUES: list[Any] = ["a", "", 1, None, ["a", "b"], ("c",), [], [1, None], [_Unprintable()]]


_OPERATIONS = {
    "set": lambda target, key, value: target.__setitem__(key, value),
    "get": lambda target, key, value: target[key],
    "del": lambda target, key, value: target.__delitem__(key),
    "get_list": lambda target, key, value: target.get_list(key),
    "stored": lambda target, key, value: target._stored_key(key),
    "contains": lambda target, key, value: key in target,
    "pop": lambda target, key, value: target.pop(key, "default"),
    "clear": lambda target, key, value: target.clear(),
    "update": lambda target, key, value: target.update({key: value}),
    "setdefault": lambda target, key, value: target.setdefault(key, value),
}


def _call(target: Any, op: str, key: Any, value: Any) -> Any:
    try:
        return ("ok", _OPERATIONS[op](target, key, value))
    except Exception as exc:  # noqa: BLE001 - the failure is part of the outcome
        return (type(exc).__name__, str(exc))


def _state(target: Any) -> tuple:
    return (list(target), {k: (s, list(v)) for k, (s, v) in target._values.items()}, dict(target._stored))


@pytest.mark.parametrize("seed", range(60))
def test_each_operation_does_what_it_did_before(seed: int) -> None:
    rng = random.Random(seed)
    new, old = MultiValueMap(), _OldMap()
    ops = ["set", "set", "set", "get", "del", "get_list", "stored", "contains", "pop", "clear", "update", "setdefault"]
    for _ in range(80):
        op, key, value = rng.choice(ops), rng.choice(KEYS), rng.choice(VALUES)
        assert _call(new, op, key, value) == _call(old, op, key, value), (op, key, value)
        assert _state(new) == _state(old)
