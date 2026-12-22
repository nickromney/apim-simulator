"""Measure how deeply nested a value a recursive walk can copy, whatever stack the test runner holds.

mutmut calls pytest from hundreds of frames down, and `python -m pytest` from a few more than `uv run
pytest`, so a depth measured against the plain recursion limit moves with the runner.

Under mutmut the measurement means nothing at all: every function in the copied `app/` is called through
a trampoline, which adds frames to each level of a walk. `skip_under_mutmut` says so.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Callable
from typing import Any

import pytest


def deepest(copy: Callable[[int], Any]) -> int:
    """The deepest nesting `copy` gets through before the recursion limit, by bisection."""
    low, high = 0, sys.getrecursionlimit()
    while high - low > 1:
        middle = (low + high) // 2
        try:
            copy(middle)
        except RecursionError:
            high = middle
        else:
            low = middle
    return low


def with_headroom(measure: Callable[[], Any], frames: int = 1000) -> Any:
    """Run `measure` with `frames` of recursion budget above this call, however deep the runner started it:
    a runner such as mutmut calls the test from hundreds of frames down."""
    depth, frame = 0, sys._getframe()
    while frame is not None:
        depth, frame = depth + 1, frame.f_back
    limit = sys.getrecursionlimit()
    sys.setrecursionlimit(depth + frames)
    try:
        return measure()
    finally:
        sys.setrecursionlimit(limit)


def skip_under_mutmut() -> None:
    """Skip a frames-per-level test where mutmut's trampolines add frames to every call into `app/`.

    Checked at run time, not collection: mutmut sets MUTANT_UNDER_TEST for its stats pass and per mutant.
    """
    if os.environ.get("MUTANT_UNDER_TEST"):
        pytest.skip("mutmut's trampolines add frames to every call, so the depth a walk reaches is not its own")
