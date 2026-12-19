"""`_normalised_path_tail` collapses `//` with a pattern compiled once; it must agree with the per-call pattern."""

from __future__ import annotations

import random
import re

import pytest

from app.request_pipeline import _ESCAPED_UNRESERVED, _STRAY_PERCENT, _normalised_path_tail


def _reference(raw: str) -> str:
    raw = _ESCAPED_UNRESERVED.sub(lambda match: chr(int(match.group(1), 16)), raw)
    raw = re.sub(r"/{2,}", "/", raw)
    return _STRAY_PERCENT.sub("%25", raw).replace("\\", "%5C")


@pytest.mark.parametrize("seed", range(10))
def test_path_tail_matches_the_reference(seed: int) -> None:
    rng = random.Random(seed)
    alphabet = ["/", "//", "a", "%", "%41", "%2F", "%2f", "\\", "%zz", ".", "~", "%7E"]
    for _ in range(500):
        raw = "".join(rng.choice(alphabet) for _ in range(rng.randrange(10)))
        assert _normalised_path_tail(raw) == _reference(raw), raw
