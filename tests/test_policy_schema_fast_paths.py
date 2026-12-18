"""validate-content reads a body the same way with and without the shortcuts in app/policy_schema.py.

`_readable_json` blanks a comma before a closing brace, outside strings; it now returns the text at
once when no `,` and `}` can be adjacent. `_normalise_json_value` used to rebuild the parsed body as an
equal copy when property names keep their case.
"""

from __future__ import annotations

import json
import random
import re
from typing import Any

from app.policy_schema import _normalise_json_value, _readable_json

_STRING_OR_LAST_COMMA = re.compile(r'"(?:\\.|[^"\\])*"|(?<=[\w"}\]]),(?=\s*})')


def _reference_readable(text: str) -> str:
    return _STRING_OR_LAST_COMMA.sub(lambda match: " " if match.group() == "," else match.group(), text)


def _reference_normalise(value: Any, *, case_insensitive: bool) -> Any:
    if isinstance(value, list):
        return [_reference_normalise(item, case_insensitive=case_insensitive) for item in value]
    if not isinstance(value, dict):
        return value
    return {
        (key.casefold() if case_insensitive else key): _reference_normalise(item, case_insensitive=case_insensitive)
        for key, item in value.items()
    }


_FRAGMENTS = ['{"a":1,}', '{"a": [1, 2,] }', '"x,}"', '{"a":"b,}c"}', ",}", ", \n}", '{"k":{"n":1 , }}', '"\\",}"', "[1,2]",
              '{"a":1}', "{,}", '{"a":,}', "}", ",", " ", '"', "\\", "tru", "{", '{"é":"ü,}"}', "\t,\t}"]  # fmt: skip


def test_readable_json_matches_the_unshortcut_substitution() -> None:
    rng = random.Random(7)
    changed = unchanged = 0
    for _ in range(4000):
        text = "".join(rng.choice(_FRAGMENTS) for _ in range(rng.randrange(0, 7)))
        expected = _reference_readable(text)
        assert _readable_json(text) == expected, text
        changed += expected != text
        unchanged += expected == text
    assert changed > 200 and unchanged > 200


def test_readable_json_still_blanks_a_trailing_comma_and_leaves_strings_alone() -> None:
    assert _readable_json('{"a":1,}') == '{"a":1 }'
    assert _readable_json('{"a":"x,}"}') == '{"a":"x,}"}'
    assert _readable_json('{"a": 1}') == '{"a": 1}'


def _random_json(rng: random.Random, depth: int = 0) -> Any:
    kind = rng.randrange(6 if depth < 4 else 3)
    if kind == 0:
        return rng.choice(["a", "B", "", "é"])
    if kind == 1:
        return rng.choice([1, 2.5, True, None])
    if kind == 2:
        return rng.randrange(100)
    if kind in (3, 4):
        return {
            rng.choice(["Name", "name", "ID", "id", "É"]): _random_json(rng, depth + 1) for _ in range(rng.randrange(4))
        }
    return [_random_json(rng, depth + 1) for _ in range(rng.randrange(4))]


def test_normalise_json_value_is_equal_to_the_rebuilt_copy_and_never_changes_its_input() -> None:
    rng = random.Random(11)
    for _ in range(500):
        value = _random_json(rng)
        before = json.dumps(value, sort_keys=False)
        for case_insensitive in (False, True):
            result = _normalise_json_value(value, case_insensitive=case_insensitive)
            assert result == _reference_normalise(value, case_insensitive=case_insensitive)
            assert list(json.dumps(result)) == list(
                json.dumps(_reference_normalise(value, case_insensitive=case_insensitive))
            )
        assert json.dumps(value, sort_keys=False) == before
