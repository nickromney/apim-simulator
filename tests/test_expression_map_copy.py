"""ExpressionMap copies a plain dict of string keys in one step; the result must equal the per-key loop.

The reference below is a frozen copy of the loop the constructor used before
the shortcut, so the oracle does not share the code under test.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.apim_expr import _ExpressionVariables
from app.apim_expr_runtime import ExpressionMap


def _reference(data: Any) -> list[tuple[Any, Any]]:
    copied: dict[str, Any] = {}
    for key, value in (data or {}).items():
        copied[str(key)] = value
    return list(copied.items())


class _StrKey(str):
    pass


class _ListedItems(dict):
    """A dict subclass that lists only some entries, as context.Variables does."""

    def items(self):  # type: ignore[override]
        return [(key, value) for key, value in dict.items(self) if not key.startswith("_")]


_SOURCES: dict[str, Any] = {
    "none": None,
    "empty": {},
    "strings": {"b": 1, "a": [1, 2], "B": {"n": 1}, "_hidden": 3},
    "many": {f"variable_{index}": index for index in range(80)},
    "integer key": {1: "one", "x": "y"},
    "colliding keys": {1: "int", "1": "str", "a": "a"},
    "str subclass key": {_StrKey("k"): "v", "plain": 1},
    "listed subclass": _ListedItems({"shown": 1, "_working": 2}),
    "expression map": ExpressionMap({"x": 1, "Y": 2}),
    "variables view": _ExpressionVariables({"route": "r", "_x": 1, "shown": 2}),
}


@pytest.mark.parametrize("source", list(_SOURCES.values()), ids=list(_SOURCES))
@pytest.mark.parametrize("kind", [ExpressionMap, _ExpressionVariables])
def test_the_copy_equals_the_per_key_loop(source: Any, kind: type[ExpressionMap]) -> None:
    copied = kind(source, dictionary="Variables")
    assert list(dict.items(copied)) == _reference(source)
    assert [type(key) for key in dict.keys(copied)] == [str] * len(copied.keys())
    assert copied.dictionary == "Variables"


def test_the_copy_is_independent_of_its_source() -> None:
    source: dict[str, Any] = {"a": 1, "b": 2}
    copied = ExpressionMap(source)
    source["c"] = 3
    del source["a"]
    copied["d"] = 4
    assert list(dict.items(copied)) == [("a", 1), ("b", 2), ("d", 4)]
    assert source == {"b": 2, "c": 3}


def test_no_class_overrides_item_assignment() -> None:
    # The shortcut stores entries without calling __setitem__; an override would be skipped.
    assert ExpressionMap.__setitem__ is dict.__setitem__
    assert _ExpressionVariables.__setitem__ is dict.__setitem__
