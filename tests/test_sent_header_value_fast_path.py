"""`sent_header_value` and `as_header_pairs` skip work a value cannot need; they must still agree with the old code.

The reference functions below are the implementations as they were before the
fast path: the fold pattern compiled through `re.sub` for every value, and the
set of one-line-per-value headers built on every call. Seeded random values
mix CR, LF, spaces, tabs, .NET whitespace and characters outside Latin-1.
"""

from __future__ import annotations

import random
import re

import pytest

from app.latin1_best_fit import latin1_best_fit
from app.policy_model import MultiValueMap, blank_header_value, sent_header_value

ALPHABET = [
    "a",
    "Z",
    ",",
    " ",
    "\t",
    "\r",
    "\n",
    "\r\n",
    "\r\n ",
    "\r\n\t",
    "\x85",
    "\u3000",
    "Ł",
    "€",
    "é",
    "𝄞",
    "\xa0",
]
NAMES = [
    *("X-One", "x-one", "Content-Type", "cookie", "User-Agent", "Set-Cookie", "date", "X-Other", "İ", "Accept"),
    *("Expires", "if-modified-since", "If-Unmodified-Since", "last-modified", "Proxy-Authenticate"),
    *("retry-after", "Warning", "WWW-Authenticate"),
]


def _reference_sent_header_value(value: str) -> str:
    if blank_header_value(value):
        return latin1_best_fit(value)
    text = re.sub(r"\r\n(?=[ \t])", "  ", value).strip(" \t")
    return text if text.isascii() else latin1_best_fit(text)


def _reference_header_pairs(target: MultiValueMap, *, to_caller: bool = False) -> list[tuple[str, str]]:
    separate = {
        "content-type",
        "cookie",
        "date",
        "expires",
        "if-modified-since",
        "if-unmodified-since",
        "last-modified",
        "proxy-authenticate",
        "retry-after",
        "set-cookie",
        "user-agent",
        "warning",
        "www-authenticate",
    }
    pairs: list[tuple[str, str]] = []
    for name, values in target.as_dict_lists().items():
        lines = values if name.lower() in separate else [",".join(values)]
        pairs.extend(
            (name, _reference_sent_header_value(line)) for line in lines if not (to_caller and blank_header_value(line))
        )
    return pairs


def _value(rng: random.Random) -> str:
    return "".join(rng.choice(ALPHABET) for _ in range(rng.randrange(8)))


@pytest.mark.parametrize("seed", range(20))
def test_sent_header_value_matches_the_reference(seed: int) -> None:
    rng = random.Random(seed)
    for _ in range(500):
        value = _value(rng)
        assert sent_header_value(value) == _reference_sent_header_value(value), repr(value)


@pytest.mark.parametrize("seed", range(20))
def test_header_pairs_match_the_reference(seed: int) -> None:
    rng = random.Random(seed)
    for _ in range(50):
        target = MultiValueMap()
        for _ in range(rng.randrange(6)):
            target.set_list(rng.choice(NAMES), [_value(rng) for _ in range(rng.randrange(3))])
        for to_caller in (False, True):
            assert target.as_header_pairs(to_caller=to_caller) == _reference_header_pairs(target, to_caller=to_caller)


def test_a_fold_is_still_replaced() -> None:
    assert sent_header_value("a\r\n b") == "a   b"
    assert sent_header_value("a\r\n\tb") == "a  \tb"
    assert sent_header_value("a\r\nb") == "a\r\nb"
