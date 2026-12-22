"""Test IDs that survive being passed back to pytest on a command line.

pytest escapes a backslash or a non-ASCII character in a parametrize ID, so the node ID it reports
differs from the one it accepts as an argument. mutmut reruns the tests it collected by node ID, and an
ID it cannot select fails the whole run with "not found". Spell such characters as code points instead.
"""

from __future__ import annotations


def plain(text: str) -> str:
    """`text` with each backslash, non-ASCII or unprintable character written as U+XXXX."""
    return "".join(c if c.isascii() and c.isprintable() and c != "\\" else f"U+{ord(c):04X}" for c in text)
