"""The check of a header value a policy sets answers as before; the reference is a frozen copy of the old check."""

from __future__ import annotations

import random
import re

import pytest

from app.policy_model import blank_header_value
from app.policy_rewrite import _unusable_header_value


def _reference(value: str) -> str | None:
    if blank_header_value(value):
        return None
    folded = re.sub(r"\r\n(?=[ \t])", "", "".join(chr(ord(character) & 0xFF) for character in value))
    if "\r" in folded or "\n" in folded:
        return "Specified value has invalid CRLF characters."
    if any((character < " " and character != "\t") or character == "\x7f" for character in folded):
        return "Specified value has invalid Control characters."
    return None


@pytest.mark.parametrize("block", range(0, 0x3000, 0x100))
def test_every_single_character_inside_a_value(block: int) -> None:
    for code in range(block, block + 0x100):
        value = f"a{chr(code)}b"
        assert _unusable_header_value(value) == _reference(value), hex(code)


_PIECES = [
    "a",
    " ",
    "\t",
    "\r\n ",
    "\r\n\t",
    "\r\n",
    "\r",
    "\n",
    "\x00",
    "\x1f",
    "\x7f",
    "\x80",
    "\u010a",
    "\u017f",
    "é",
]


@pytest.mark.parametrize("seed", range(30))
def test_random_values_match(seed: int) -> None:
    rng = random.Random(seed)
    for _ in range(200):
        value = "".join(rng.choice(_PIECES) for _ in range(rng.randint(0, 8)))
        assert _unusable_header_value(value) == _reference(value), repr(value)
